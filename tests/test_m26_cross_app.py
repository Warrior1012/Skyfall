"""M26 regression tests for scoped cross-application DAG execution."""
import hashlib
import time

import pytest

from orchestrator.action_contract import DesktopObservation, EvidenceSource
from orchestrator.contracts import (
    OutputSpec, ParamRef, ParamSpec, Plan, RiskLevel, SideEffect,
    TaskNode, ValidatedPlan, ValueType, SkillSpec,
)
from orchestrator.cross_app import (
    AllowedWindowRegistry,
    ApplicationIdentity,
    ApplicationSwitchController,
    ArtifactReference,
    CrossAppError,
    M26PostconditionEvidence,
    TaskScope,
    UnknownDesktopOutcome,
    WindowCandidate,
    WindowIdentityError,
    application_switch_skill_spec,
    register_application_switch_binding,
    validate_cross_app_plan,
)
from orchestrator.executor import ExecutionError, Executor
from orchestrator.planning import validate_plan_json
from orchestrator.policy import PolicyGate, PolicyReceipt
from orchestrator.postconditions import (
    ActionBinding, EvaluationPolicy, PostActionObservation, PostconditionKind,
    PostconditionReason, PostconditionResult, PostconditionSpec, PostconditionStatus,
    UIAControlEvidence, evaluate_postcondition,
)
from orchestrator.registry import SkillRegistry
from orchestrator.secret_vault import SecretParamRef
from orchestrator.skills.base import CancellationToken, ExecutionCancelled, ExecutionContext, SkillRuntimeRegistry
from orchestrator.state import StateStore
from orchestrator.workspace import Workspace
from orchestrator.windows_cross_app import WindowsWindowBackend, WindowsWindowBackendError


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def app(app_id, process_name):
    return ApplicationIdentity(app_id, digest("trusted-image:" + app_id), (process_name,))


def window(application, pid, hwnd, process_name, title, *, process_creation_time=None):
    return WindowCandidate(
        pid=pid,
        hwnd=hwnd,
        application_identity_sha256=application.identity_sha256,
        process_name=process_name,
        title_sha256=digest(title),
        process_creation_time=process_creation_time or (pid * 100000 + hwnd),
    )


def make_observation(candidate, *, observed_at=None, ttl=5.0):
    return DesktopObservation(
        observation_id=digest(f"{candidate.window_id}:{time.monotonic_ns()}"),
        source=EvidenceSource.UIA,
        window=candidate.as_identity(),
        elements=(),
        observed_monotonic=time.monotonic() if observed_at is None else observed_at,
        ttl_seconds=ttl,
        host_fingerprint=digest("uia:" + candidate.window_id),
    )


def environment(tmp_path, *, browser_observer=None, activate_hook=None, stop_check=None):
    editor_app = app("editor", "editor.exe")
    browser_app = app("browser", "browser.exe")
    editor = window(editor_app, 101, 1001, "editor.exe", "report.docx")
    browser = window(browser_app, 202, 2002, "browser.exe", "research")
    candidates = [editor, browser]
    foreground = [editor]
    registry = AllowedWindowRegistry(
        {"editor": editor_app, "browser": browser_app},
        enumerate_windows=lambda: tuple(candidates),
    )
    editor_binding = registry.bind("editor", window_id=editor.window_id)
    browser_binding = registry.bind("browser", window_id=browser.window_id)

    def observe(binding):
        candidate = browser if binding.application_id == "browser" else editor
        if browser_observer is not None and binding.application_id == "browser":
            return browser_observer(candidate)
        return make_observation(candidate)

    def activate(binding):
        if activate_hook is not None:
            activate_hook(binding, foreground)
        foreground[0] = binding.candidate
        return True

    controller = ApplicationSwitchController(
        registry,
        activate_exact=activate,
        foreground_window=lambda: foreground[0],
        observe_window=observe,
        stop_check=stop_check,
    )
    workspace = Workspace(tmp_path / "workspaces", "task-m26", min_free_disk_bytes=0)
    scope = TaskScope(
        "task-m26", workspace, registry,
        allowed_windows={"editor": editor.window_id, "browser": browser.window_id},
        initial_application_id="editor",
        node_application_ids={"read": "editor", "search": "browser"},
        switch_node_targets={"switch-browser": "browser"},
        application_independent_nodes=(),
        switch_controller=controller,
    )
    return {
        "editor_app": editor_app, "browser_app": browser_app,
        "editor": editor, "browser": browser, "candidates": candidates,
        "foreground": foreground, "registry": registry,
        "editor_binding": editor_binding, "browser_binding": browser_binding,
        "controller": controller, "workspace": workspace, "scope": scope,
    }


def policy_context(scope, node_id, *, risk=RiskLevel.L2_CONFIRM, approval_id="receipt"):
    scope.bind_plan(digest("plan"), digest("registry"))
    return ExecutionContext(
        plan_id=scope.task_id,
        node_id=node_id,
        workspace=scope.workspace,
        cancellation=CancellationToken(),
        policy_receipt=PolicyReceipt(
            plan_digest=digest("plan"),
            node_id=node_id,
            risk_level=risk,
            approval_id=approval_id,
            approved=True,
        ),
        task_scope=scope,
    )


def test_task_scope_is_bound_to_one_exact_plan_and_registry(tmp_path):
    env = environment(tmp_path)
    scope = env["scope"]
    scope.bind_plan(digest("plan-one"), digest("registry-one"))
    with pytest.raises(CrossAppError, match="different validated plan"):
        scope.bind_plan(digest("plan-two"), digest("registry-one"))
    with pytest.raises(CrossAppError, match="different skill registry"):
        scope.bind_plan(digest("plan-one"), digest("registry-two"))


def test_windows_application_identity_requires_a_pinned_validated_publisher():
    thumbprint = "A" * 40
    backend = object.__new__(WindowsWindowBackend)
    backend.identity_resolver = lambda _pid: (
        digest("signed-image"), "editor.exe", thumbprint, 123456789,
    )
    backend.trusted_publisher_thumbprints = {"editor": frozenset({thumbprint})}
    identity = backend.application_identity("editor", 101)
    assert identity.application_id == "editor"
    assert identity.identity_sha256 == digest("signed-image")

    backend.trusted_publisher_thumbprints = {"editor": frozenset({"B" * 40})}
    with pytest.raises(WindowsWindowBackendError, match="publisher allowlist"):
        backend.application_identity("editor", 101)


def test_windows_authenticode_verifier_fails_closed_on_untrusted_signature(monkeypatch):
    import ctypes

    class FakeFunction:
        def __init__(self, result):
            self.result = result
            self.argtypes = None
            self.restype = None
        def __call__(self, *_args):
            return self.result

    class FakeWinTrust:
        def __init__(self):
            self.WinVerifyTrust = FakeFunction(0x800B0100)  # TRUST_E_NOSIGNATURE
            self.WTHelperProvDataFromStateData = FakeFunction(lambda _state: 0)
            self.WTHelperGetProvSignerFromChain = FakeFunction(lambda *_args: 0)
            self.WTHelperGetProvCertFromChain = FakeFunction(lambda *_args: 0)

    class FakeCrypt32:
        def __init__(self):
            self.CertGetCertificateContextProperty = FakeFunction(False)

    monkeypatch.setattr(
        ctypes, "WinDLL",
        lambda name, **_kwargs: FakeWinTrust() if name == "wintrust" else FakeCrypt32(),
        raising=False,
    )
    backend = object.__new__(WindowsWindowBackend)
    with pytest.raises(WindowsWindowBackendError, match="signature or trust chain is invalid"):
        backend._authenticode_thumbprint(r"C:\\Program Files\\Example\\app.exe")


def test_windows_authenticode_extracts_thumbprint_only_after_winverifytrust(monkeypatch):
    import ctypes

    expected = bytes(range(32))
    expected_hex = expected.hex().upper()
    provider_cert = type(
        "ProviderCert",
        (ctypes.Structure,),
        {"_fields_": [("cbStruct", ctypes.c_uint32), ("pCert", ctypes.c_void_p)]},
    )()
    provider_cert.cbStruct = ctypes.sizeof(provider_cert)
    provider_cert.pCert = ctypes.c_void_p(0x1234)

    class FakeFunction:
        def __init__(self, callback):
            self.callback = callback
            self.argtypes = None
            self.restype = None
        def __call__(self, *args):
            return self.callback(*args)

    class FakeWinTrust:
        def __init__(self):
            def verify(_hwnd, _action, _data_ptr):
                # Model the WinVerifyTrust result only; ctypes marshaling is
                # exercised by the production Windows integration separately.
                return 0
            self.WinVerifyTrust = FakeFunction(verify)
            self.WTHelperProvDataFromStateData = FakeFunction(lambda _state: 0x1000)
            self.WTHelperGetProvSignerFromChain = FakeFunction(lambda *_args: 0x2000)
            self.WTHelperGetProvCertFromChain = FakeFunction(lambda *_args: ctypes.addressof(provider_cert))

    class FakeCrypt32:
        def __init__(self):
            def get_property(_cert, prop_id, buffer, size_ptr):
                assert prop_id == 107
                ctypes.memmove(buffer, expected, len(expected))
                ctypes.cast(size_ptr, ctypes.POINTER(ctypes.c_uint32)).contents.value = len(expected)
                return True
            self.CertGetCertificateContextProperty = FakeFunction(get_property)

    monkeypatch.setattr(
        ctypes, "WinDLL",
        lambda name, **_kwargs: FakeWinTrust() if name == "wintrust" else FakeCrypt32(),
        raising=False,
    )
    backend = object.__new__(WindowsWindowBackend)
    assert backend._authenticode_thumbprint(r"C:\\Program Files\\Example\\app.exe") == expected_hex


def test_windows_authenticode_thumbprints_are_strictly_normalized():
    assert WindowsWindowBackend._normalise_thumbprint(" ".join(["AA"] * 20)) == "A" * 40
    with pytest.raises(WindowsWindowBackendError, match="thumbprint is invalid"):
        WindowsWindowBackend._normalise_thumbprint("not-a-certificate-pin")


def test_registry_rejects_window_identity_mismatch_and_pid_hwnd_reuse(tmp_path):
    env = environment(tmp_path)
    registry = env["registry"]
    original = env["editor_binding"]

    env["candidates"][:] = [
        window(env["editor_app"], 999, 1001, "editor.exe", "report.docx"),
        env["browser"],
    ]
    with pytest.raises(WindowIdentityError, match="PID/HWND"):
        registry.assert_live(original)

    env["candidates"][:] = [
        window(env["editor_app"], 101, 1001, "editor.exe", "unexpected-document"),
        env["browser"],
    ]
    with pytest.raises(WindowIdentityError, match="PID/HWND|application identity"):
        registry.assert_live(original)

    # Same PID/HWND, executable identity, process name and title can still be
    # a different process instance after PID reuse.
    env["candidates"][:] = [
        window(
            env["editor_app"], 101, 1001, "editor.exe", "report.docx",
            process_creation_time=original.candidate.process_creation_time + 1,
        ),
        env["browser"],
    ]
    with pytest.raises(WindowIdentityError, match="PID/HWND"):
        registry.assert_live(original)


def test_registry_rejects_unauthorized_application_or_window(tmp_path):
    env = environment(tmp_path)
    with pytest.raises(WindowIdentityError, match="not allowed"):
        env["registry"].eligible_windows("payments")
    with pytest.raises(WindowIdentityError, match="missing, ambiguous|not allowlisted"):
        env["registry"].bind("editor", window_id="303:3003")


def test_observation_from_one_application_cannot_be_recorded_for_another(tmp_path):
    env = environment(tmp_path)
    wrong = make_observation(env["browser"])
    with pytest.raises(WindowIdentityError, match="does not match"):
        env["scope"].record_observation("editor", wrong)


def test_scoped_observations_are_separate_and_must_be_fresh(tmp_path):
    env = environment(tmp_path)
    editor_obs = env["controller"].observe_current(env["scope"], "editor")
    assert env["scope"].latest_observation("editor").observation is editor_obs
    env["foreground"][0] = env["browser"]
    with pytest.raises(WindowIdentityError, match="not foreground"):
        env["controller"].observe_current(env["scope"], "editor")
    browser_obs = env["controller"].switch(
        policy_context(env["scope"], "switch-browser"), "browser",
    )
    assert browser_obs.window.window_id == env["browser"].window_id
    assert env["scope"].latest_observation("browser").observation is browser_obs
    with pytest.raises(CrossAppError, match="No fresh observation"):
        env["scope"].latest_observation("editor", now_monotonic=browser_obs.observed_monotonic + 99)


def test_switch_requires_consumed_policygate_receipt_and_explicit_switch_node(tmp_path):
    env = environment(tmp_path)
    with pytest.raises(CrossAppError, match="not authorized"):
        env["controller"].switch(
            policy_context(env["scope"], "other-node"), "browser",
        )
    with pytest.raises(CrossAppError, match="human approval receipt"):
        env["controller"].switch(
            policy_context(env["scope"], "switch-browser", approval_id=None), "browser",
        )
    automatic = policy_context(env["scope"], "switch-browser", risk=RiskLevel.L1_AUTO, approval_id=None)
    with pytest.raises(CrossAppError, match="human approval receipt"):
        env["controller"].switch(automatic, "browser")
    result = env["controller"].switch(
        policy_context(env["scope"], "switch-browser"), "browser",
    )
    assert result.window.window_id == env["browser"].window_id
    assert env["scope"].current_application_id == "browser"


def test_stale_post_switch_observation_suspends_the_task(tmp_path):
    def stale(candidate):
        return make_observation(candidate, observed_at=time.monotonic() - 2, ttl=0.1)

    env = environment(tmp_path, browser_observer=stale)
    with pytest.raises(WindowIdentityError, match="stale"):
        env["controller"].switch(
            policy_context(env["scope"], "switch-browser"), "browser",
        )
    assert env["scope"].switch_uncertain is True
    with pytest.raises(CrossAppError, match="uncertain"):
        env["scope"].check_cancelled()


def test_window_switch_cancellation_is_authoritative(tmp_path):
    holder = {}

    def cancel_during_activation(_binding, _foreground):
        holder["token"].cancel()

    env = environment(tmp_path, activate_hook=cancel_during_activation)
    env["scope"].bind_plan(digest("plan"), digest("registry"))
    token = CancellationToken()
    holder["token"] = token
    context = ExecutionContext(
        plan_id=env["scope"].task_id,
        node_id="switch-browser",
        workspace=env["workspace"],
        cancellation=token,
        policy_receipt=PolicyReceipt(digest("plan"), "switch-browser", RiskLevel.L2_CONFIRM, "receipt", True),
        task_scope=env["scope"],
    )
    with pytest.raises(ExecutionCancelled):
        env["controller"].switch(context, "browser")
    assert env["scope"].cancelled is True
    assert len(env["scope"].secret_vault) == 0


def make_cross_app_plan(registry, *, add_switch_dependency=True, type_mismatch=False):
    search_param_type = ValueType.INTEGER if type_mismatch else ValueType.STRING
    registry.register(application_switch_skill_spec())
    registry_specs = [
        SkillSpec(
            "read_document", 1, "Read text from the selected document.",
            outputs=(OutputSpec("text", ValueType.STRING),),
            base_risk=RiskLevel.L1_AUTO, side_effect=SideEffect.NONE,
        ),
        SkillSpec(
            "search_web", 1, "Search using a typed input.",
            params=(ParamSpec("query", search_param_type),),
            outputs=(OutputSpec("summary", ValueType.STRING),),
            base_risk=RiskLevel.L1_AUTO, side_effect=SideEffect.NONE,
        ),
        SkillSpec(
            "write_document", 1, "Write the selected content to the document.",
            params=(ParamSpec("body", ValueType.STRING),),
            base_risk=RiskLevel.L3_EXPLICIT, side_effect=SideEffect.UI_INPUT,
            idempotent=False,
        ),
    ]
    for spec in registry_specs:
        registry.register(spec)
    registry.freeze()
    nodes = (
        TaskNode("read", "read_document", {}),
        TaskNode("switch-browser", "switch_application", {"application_id": "browser"}, ("read",)),
        TaskNode(
            "search", "search_web", {"query": ParamRef("read", "text")},
            ("read", "switch-browser") if add_switch_dependency else ("read",),
        ),
        TaskNode("switch-editor", "switch_application", {"application_id": "editor"}, ("search",)),
        TaskNode(
            "write", "write_document", {"body": ParamRef("search", "summary")},
            ("search", "switch-editor"),
        ),
    )
    plan = Plan(1, "Read, research, and update a document", nodes)
    return ValidatedPlan(plan, nodes, digest("cross-app-plan"), registry.digest)


def test_cross_app_dag_requires_explicit_switch_and_typed_dependencies(tmp_path):
    env = environment(tmp_path)
    registry = SkillRegistry()
    plan = make_cross_app_plan(registry)
    scope = TaskScope(
        env["scope"].task_id, env["workspace"], env["registry"],
        allowed_windows={"editor": env["editor"].window_id, "browser": env["browser"].window_id},
        initial_application_id="editor",
        node_application_ids={"read": "editor", "search": "browser", "write": "editor"},
        switch_node_targets={"switch-browser": "browser", "switch-editor": "editor"},
        application_independent_nodes=(),
        switch_controller=env["controller"],
    )
    validate_cross_app_plan(plan, registry, scope)


def test_cross_app_plan_rejects_unclassified_dag_node(tmp_path):
    env = environment(tmp_path)
    registry = SkillRegistry()
    plan = make_cross_app_plan(registry)
    scope = TaskScope(
        env["scope"].task_id, env["workspace"], env["registry"],
        allowed_windows={"editor": env["editor"].window_id, "browser": env["browser"].window_id},
        initial_application_id="editor",
        node_application_ids={"read": "editor", "search": "browser", "write": "editor"},
        switch_node_targets={"switch-browser": "browser", "switch-editor": "editor"},
        switch_controller=env["controller"],
    )
    # An omitted classification is not implicitly treated as an app-free skill.
    scope.application_independent_nodes
    with pytest.raises(CrossAppError, match="Every DAG node"):
        validate_cross_app_plan(plan, registry, TaskScope(
            env["scope"].task_id, env["workspace"], env["registry"],
            allowed_windows={"editor": env["editor"].window_id, "browser": env["browser"].window_id},
            initial_application_id="editor",
            node_application_ids={"read": "editor", "search": "browser"},
            switch_node_targets={"switch-browser": "browser", "switch-editor": "editor"},
            switch_controller=env["controller"],
        ))


def test_cross_app_dag_rejects_missing_switch_dependency(tmp_path):
    env = environment(tmp_path)
    registry = SkillRegistry()
    plan = make_cross_app_plan(registry, add_switch_dependency=False)
    scope = TaskScope(
        env["scope"].task_id, env["workspace"], env["registry"],
        allowed_windows={"editor": env["editor"].window_id, "browser": env["browser"].window_id},
        initial_application_id="editor",
        node_application_ids={"read": "editor", "search": "browser", "write": "editor"},
        switch_node_targets={"switch-browser": "browser", "switch-editor": "editor"},
        switch_controller=env["controller"],
    )
    with pytest.raises(CrossAppError, match="explicit switch|depend on"):
        validate_cross_app_plan(plan, registry, scope)


def test_cross_app_dag_rejects_mismatched_input_output_schema(tmp_path):
    env = environment(tmp_path)
    registry = SkillRegistry()
    plan = make_cross_app_plan(registry, type_mismatch=True)
    scope = TaskScope(
        env["scope"].task_id, env["workspace"], env["registry"],
        allowed_windows={"editor": env["editor"].window_id, "browser": env["browser"].window_id},
        initial_application_id="editor",
        node_application_ids={"read": "editor", "search": "browser", "write": "editor"},
        switch_node_targets={"switch-browser": "browser", "switch-editor": "editor"},
        switch_controller=env["controller"],
    )
    with pytest.raises(CrossAppError, match="type schema"):
        validate_cross_app_plan(plan, registry, scope)


def test_artifact_ref_is_an_explicit_typed_cross_app_dag_value(tmp_path):
    env = environment(tmp_path)
    registry = SkillRegistry([
        SkillSpec(
            "publish_artifact", 1, "Publish a typed workspace reference.",
            outputs=(OutputSpec("document", ValueType.ARTIFACT_REF),),
            base_risk=RiskLevel.L1_AUTO, side_effect=SideEffect.NONE,
        ),
        SkillSpec(
            "consume_artifact", 1, "Consume a typed workspace reference.",
            params=(ParamSpec("document", ValueType.ARTIFACT_REF),),
            outputs=(),
            base_risk=RiskLevel.L1_AUTO, side_effect=SideEffect.NONE,
        ),
    ])
    registry.freeze()
    plan = validate_plan_json(
        '{"version":1,"objective":"Transfer a document artifact",'
        '"nodes":[{"id":"publish","skill":"publish_artifact","params":{}},'
        '{"id":"consume","skill":"consume_artifact","depends_on":["publish"],'
        '"params":{"document":{"$ref":{"node":"publish","output":"document"}}}}]}',
        registry,
    )
    scope = TaskScope(
        env["scope"].task_id, env["workspace"], env["registry"],
        allowed_windows={"editor": env["editor"].window_id},
        initial_application_id=None,
        application_independent_nodes={"publish", "consume"},
    )
    validate_cross_app_plan(plan, registry, scope)


def test_typed_artifact_reference_is_task_bound_and_content_hashed(tmp_path):
    env = environment(tmp_path)
    env["workspace"].write_bytes("handoff/research.txt", b"selected facts")
    reference = env["scope"].publish_artifact("handoff/research.txt", media_type="text/plain")
    assert isinstance(reference, ArtifactReference)
    assert env["scope"].read_artifact_reference(reference) == b"selected facts"
    with pytest.raises(CrossAppError, match="content changed"):
        env["scope"].read_artifact_reference({
            **reference.to_dict(), "sha256": digest("tampered"),
        })
    foreign = ArtifactReference(
        "other-task", reference.relative_path, reference.sha256,
        reference.size_bytes, reference.media_type,
    )
    with pytest.raises(CrossAppError, match="different task"):
        foreign.validate_workspace(env["workspace"])


def test_checkpoint_contains_metadata_only_and_rejects_digest_drift(tmp_path):
    env = environment(tmp_path)
    scope = env["scope"]
    secret = scope.store_secret("source.credential", "no-plaintext-in-checkpoint")
    rows = [{"node_id": "read", "state": "completed", "attempt": 1, "error_code": None}]
    assert scope.write_checkpoint(plan_digest=digest("plan"), registry_digest=digest("registry"), node_rows=rows)
    raw = env["workspace"].read_bytes(".m26/checkpoint.json")
    assert b"no-plaintext-in-checkpoint" not in raw
    assert secret.token.encode() not in raw
    restored = scope.load_checkpoint(
        plan_digest=digest("plan"), registry_digest=digest("registry"), node_rows=rows,
    )
    assert restored["node_states"][0]["state"] == "completed"
    with pytest.raises(CrossAppError, match="different validated plan|identity or digest"):
        scope.load_checkpoint(
            plan_digest=digest("other-plan"), registry_digest=digest("registry"), node_rows=rows,
        )


def test_checkpoint_reconciliation_rejects_unknown_outcome_and_never_restores_observations(tmp_path):
    env = environment(tmp_path)
    scope = env["scope"]
    rows = [{"node_id": "switch-browser", "state": "pending", "attempt": 0, "error_code": None}]
    scope.write_checkpoint(plan_digest=digest("plan"), registry_digest=digest("registry"), node_rows=rows)
    observation = env["controller"].observe_current(scope, "editor")
    assert scope.latest_observation("editor").observation is observation
    with pytest.raises(UnknownDesktopOutcome):
        scope.load_checkpoint(
            plan_digest=digest("plan"), registry_digest=digest("registry"),
            node_rows=[{"node_id": "switch-browser", "state": "outcome_unknown", "attempt": 1}],
        )
    # Loading a clean checkpoint also invalidates all old observations.
    scope.load_checkpoint(
        plan_digest=digest("plan"), registry_digest=digest("registry"), node_rows=rows,
    )
    with pytest.raises(CrossAppError, match="No fresh observation"):
        scope.latest_observation("editor")


class FakeStateStore:
    def __init__(self):
        self.calls = []

    def resolve_outcome_unknown(self, plan_id, node_id, *, resolution, note):
        self.calls.append((plan_id, node_id, resolution, note))


def test_unknown_action_requires_typed_m25_proof_and_human_reconciliation(tmp_path):
    env = environment(tmp_path)
    store = FakeStateStore()
    plan_hash = digest("plan")
    registry_hash = digest("registry")
    scope = TaskScope(
        env["scope"].task_id, env["workspace"], env["registry"],
        allowed_windows={"editor": env["editor"].window_id, "browser": env["browser"].window_id},
        initial_application_id="editor",
        node_application_ids={"read": "editor"},
        switch_node_targets={"switch-browser": "browser"},
        application_independent_nodes=(),
        switch_controller=env["controller"],
        postcondition_validator=lambda node_id, action, result: (
            node_id == "read"
            and action.proposal_id == "proposal-1"
            and result.status in {PostconditionStatus.VERIFIED, PostconditionStatus.FAILED}
        ),
    )
    scope.bind_plan(plan_hash, registry_hash)
    pre = scope.record_observation("editor", make_observation(env["editor"])).observation
    action = ActionBinding(
        proposal_id="proposal-1",
        proposal_digest=digest("proposal"),
        window_id=env["editor"].window_id,
        pre_observation_id=pre.observation_id,
        pre_fingerprint=pre.fingerprint,
        dispatched_monotonic=pre.observed_monotonic + 0.01,
    )
    scope.bind_postcondition_action("read", action)
    post = PostActionObservation(
        observation_id="fresh-post-observation",
        window_id=env["editor"].window_id,
        fingerprint=digest("post"),
        observed_monotonic=action.dispatched_monotonic + 0.1,
        ttl_seconds=3.0,
        tree_complete=True,
    )
    spec = PostconditionSpec(
        "save-button-enabled", PostconditionKind.CONTROL_ENABLED, "save-button", "Button",
    )
    policy = EvaluationPolicy(trusted_uia_adapters=frozenset({"skyfall.uia.v1"}))
    unknown = evaluate_postcondition(
        spec, action, post, [], policy=policy,
        now_monotonic=post.observed_monotonic + 0.1,
    )
    unknown_evidence = M26PostconditionEvidence(
        scope.task_id, plan_hash, "read", action, unknown,
    )
    with pytest.raises(UnknownDesktopOutcome, match="UNKNOWN"):
        scope.reconcile_unknown_action(
            store, evidence=unknown_evidence,
            human_confirmed=True, note="I inspected the result.",
        )

    verified = evaluate_postcondition(
        spec, action, post,
        [UIAControlEvidence(
            proposal_id=action.proposal_id,
            proposal_digest=action.proposal_digest,
            window_id=action.window_id,
            observation_id=post.observation_id,
            observation_fingerprint=post.fingerprint,
            observed_monotonic=post.observed_monotonic,
            adapter_id="skyfall.uia.v1",
            target_control_id="save-button",
            control_type="Button",
            present=True,
            enabled=True,
            visible=True,
            tree_complete=True,
        )],
        policy=policy,
        now_monotonic=post.observed_monotonic + 0.1,
    )
    evidence = M26PostconditionEvidence(scope.task_id, plan_hash, "read", action, verified)
    with pytest.raises(UnknownDesktopOutcome, match="human confirmation"):
        scope.reconcile_unknown_action(
            store, evidence=evidence,
            human_confirmed=False, note="I inspected the result.",
        )
    with pytest.raises(UnknownDesktopOutcome, match="another task or plan"):
        scope.reconcile_unknown_action(
            store,
            evidence=M26PostconditionEvidence(scope.task_id, digest("other-plan"), "read", action, verified),
            human_confirmed=True, note="I inspected the result.",
        )
    # A new TaskScope models process restart. It restores only the durable,
    # metadata-only M25 dispatch binding; the old DesktopObservation is not restored.
    restarted_scope = TaskScope(
        scope.task_id, scope.workspace, env["registry"],
        allowed_windows={"editor": env["editor"].window_id, "browser": env["browser"].window_id},
        initial_application_id="editor",
        node_application_ids={"read": "editor"},
        switch_node_targets={"switch-browser": "browser"},
        application_independent_nodes=(),
        switch_controller=env["controller"],
        postcondition_validator=lambda node_id, bound_action, result: (
            node_id == "read"
            and bound_action.proposal_id == "proposal-1"
            and result.status == PostconditionStatus.VERIFIED
        ),
    )
    restarted_scope.bind_plan(plan_hash, registry_hash)
    resolution = restarted_scope.reconcile_unknown_action(
        store, evidence=evidence,
        human_confirmed=True, note="I checked the target control state.",
    )
    assert resolution == "completed"
    assert store.calls[0][2] == "completed"
    assert not scope.workspace.safe_path(scope._postcondition_action_path("read")).exists()


def test_unknown_action_rejects_unregistered_or_wrong_window_action_binding(tmp_path):
    env = environment(tmp_path)
    store = FakeStateStore()
    scope = TaskScope(
        env["scope"].task_id, env["workspace"], env["registry"],
        allowed_windows={"editor": env["editor"].window_id, "browser": env["browser"].window_id},
        initial_application_id="editor",
        node_application_ids={"read": "editor"},
        switch_node_targets={"switch-browser": "browser"},
        application_independent_nodes=(),
        switch_controller=env["controller"],
        postcondition_validator=lambda *_args: True,
    )
    scope.bind_plan(digest("plan"), digest("registry"))
    pre = scope.record_observation("editor", make_observation(env["editor"])).observation
    action = ActionBinding(
        "proposal-1", digest("proposal"), env["browser"].window_id,
        pre.observation_id, pre.fingerprint, pre.observed_monotonic + 0.01,
    )
    post = PostconditionResult(
        status=PostconditionStatus.VERIFIED,
        reason_code=PostconditionReason.VERIFIED_UIA_STATE,
        condition_id="condition-1",
        proposal_id=action.proposal_id,
        observation_id="post-observation",
        evaluated_monotonic=action.dispatched_monotonic + 0.2,
        evidence_sources=("trusted_uia",),
    )
    with pytest.raises(WindowIdentityError, match="another task window"):
        scope.bind_postcondition_action("read", action)
    with pytest.raises(UnknownDesktopOutcome):
        scope.reconcile_unknown_action(
            store,
            evidence=M26PostconditionEvidence(scope.task_id, digest("plan"), "read", action, post),
            human_confirmed=True, note="I checked it.",
        )


def test_executor_switches_only_after_consuming_policygate_approval(tmp_path):
    env = environment(tmp_path)
    plan_id = "task-switch"
    workspace = Workspace(tmp_path / "switch-workspaces", plan_id, min_free_disk_bytes=0)
    registry = SkillRegistry([application_switch_skill_spec()])
    registry.freeze()
    plan = validate_plan_json(
        '{"version":1,"objective":"Switch to the approved browser",'
        '"nodes":[{"id":"switch","skill":"switch_application",'
        '"params":{"application_id":"browser"}}]}',
        registry,
    )
    task_scope = TaskScope(
        plan_id, workspace, env["registry"],
        allowed_windows={"editor": env["editor"].window_id, "browser": env["browser"].window_id},
        initial_application_id="editor",
        switch_node_targets={"switch": "browser"},
        switch_controller=env["controller"],
    )
    state = StateStore(tmp_path / "switch-state.db")
    state.create_plan(plan, plan_id=plan_id, registry=registry)
    policy = PolicyGate(registry, state)
    runtime = SkillRuntimeRegistry(registry)
    register_application_switch_binding(registry, runtime, env["controller"])
    runtime.freeze()
    executor = Executor(registry, state, policy, runtime)

    paused = executor.run(plan, plan_id=plan_id, workspace=workspace, task_scope=task_scope)
    assert paused.status == "paused"
    assert env["scope"].current_application_id == "editor"
    assert env["foreground"][0].window_id == env["editor"].window_id

    def approve(decision):
        return policy.record_human_approval(decision, confirmation_channel="typed")

    result = executor.run(
        plan, plan_id=plan_id, workspace=workspace, task_scope=task_scope,
        approval_handler=approve, resume=True,
    )
    assert result.status == "completed"
    assert state.list_nodes(plan_id)[0]["state"] == "completed"
    assert env["foreground"][0].window_id == env["browser"].window_id
    assert task_scope.current_application_id == "browser"


def test_application_switch_contract_is_non_idempotent_and_human_gated():
    spec = application_switch_skill_spec()
    assert spec.side_effect == SideEffect.UI_INPUT
    assert spec.idempotent is False
    assert spec.base_risk >= RiskLevel.L2_CONFIRM
    assert spec.params[0].name == "application_id"
    assert spec.outputs[0].name == "observation_id"


def test_executor_prepares_only_safe_interrupted_nodes_for_resume(tmp_path):
    env = environment(tmp_path)
    plan_id = "task-safe-resume"
    workspace = Workspace(tmp_path / "resume-workspaces", plan_id, min_free_disk_bytes=0)
    registry = SkillRegistry([
        SkillSpec("noop", 1, "Pure application-independent operation.",
                  outputs=(), base_risk=RiskLevel.L1_AUTO, side_effect=SideEffect.NONE),
    ])
    registry.freeze()
    plan = validate_plan_json(
        '{"version":1,"objective":"Resume a safe operation",'
        '"nodes":[{"id":"noop","skill":"noop","params":{}}]}',
        registry,
    )
    scope = TaskScope(
        plan_id, workspace, env["registry"],
        allowed_windows={"editor": env["editor"].window_id},
        initial_application_id=None,
        application_independent_nodes={"noop"},
    )
    state = StateStore(tmp_path / "resume-state.db")
    state.create_plan(plan, plan_id=plan_id, registry=registry)
    state.transition_node(plan_id, "noop", "running")
    state.set_plan_status(plan_id, "running")
    recovery = state.recover_running_nodes(plan_id)
    assert recovery["interrupted"] == 1
    policy = PolicyGate(registry, state)
    runtime = SkillRuntimeRegistry(registry)
    ran = []
    runtime.register("noop", 1, execute=lambda _ctx, _params: (ran.append(True) or {}))
    runtime.freeze()
    executor = Executor(registry, state, policy, runtime)
    requeued = executor.prepare_interrupted_resume(
        plan, plan_id=plan_id, workspace=workspace, task_scope=scope, human_confirmed=True,
    )
    assert requeued == ("noop",)
    result = executor.run(plan, plan_id=plan_id, workspace=workspace, task_scope=scope, resume=True)
    assert result.status == "completed"
    assert ran == [True]


def test_executor_refuses_to_resume_uncertain_desktop_action(tmp_path):
    env = environment(tmp_path)
    plan_id = "task-unknown-resume"
    workspace = Workspace(tmp_path / "unknown-workspaces", plan_id, min_free_disk_bytes=0)
    registry = SkillRegistry([
        SkillSpec("desktop_action", 1, "Non-idempotent desktop operation.",
                  outputs=(), base_risk=RiskLevel.L2_CONFIRM, side_effect=SideEffect.UI_INPUT,
                  idempotent=False),
    ])
    registry.freeze()
    plan = validate_plan_json(
        '{"version":1,"objective":"Do a desktop action",'
        '"nodes":[{"id":"action","skill":"desktop_action","params":{}}]}',
        registry,
    )
    scope = TaskScope(
        plan_id, workspace, env["registry"],
        allowed_windows={"editor": env["editor"].window_id},
        initial_application_id=None,
        application_independent_nodes={"action"},
    )
    state = StateStore(tmp_path / "unknown-state.db")
    state.create_plan(plan, plan_id=plan_id, registry=registry)
    state.transition_node(plan_id, "action", "running")
    state.set_plan_status(plan_id, "running")
    recovery = state.recover_running_nodes(plan_id)
    assert recovery["outcome_unknown"] == 1
    policy = PolicyGate(registry, state)
    runtime = SkillRuntimeRegistry(registry)
    runtime.register(
        "desktop_action", 1, execute=lambda _ctx, _params: {},
        verify=lambda _ctx, _params, _outputs: True,
    )
    runtime.freeze()
    executor = Executor(registry, state, policy, runtime)
    with pytest.raises(ExecutionError, match="uncertain desktop outcome"):
        executor.prepare_interrupted_resume(
            plan, plan_id=plan_id, workspace=workspace, task_scope=scope, human_confirmed=True,
        )
    assert state.list_nodes(plan_id)[0]["state"] == "outcome_unknown"


def test_executor_secretparamref_flows_across_nodes_without_checkpoint_persistence(tmp_path):
    app_identity = app("local", "worker.exe")
    candidate = window(app_identity, 404, 4404, "worker.exe", "worker")
    registry_windows = AllowedWindowRegistry(
        {"local": app_identity},
        enumerate_windows=lambda: (candidate,),
    )
    registry_windows.bind("local", window_id=candidate.window_id)
    registry = SkillRegistry([
        SkillSpec(
            "read_secret", 1, "Produce a sensitive value.",
            outputs=(OutputSpec("credential", ValueType.STRING, sensitive=True),),
            base_risk=RiskLevel.L1_AUTO, side_effect=SideEffect.NONE,
        ),
        SkillSpec(
            "consume_secret", 1, "Consume a sensitive dependency.",
            params=(ParamSpec("credential", ValueType.STRING, sensitive=True),),
            outputs=(),
            base_risk=RiskLevel.L1_AUTO, side_effect=SideEffect.NONE,
        ),
    ])
    registry.freeze()
    raw_plan = """{
      "version": 1,
      "objective": "Pass a secret reference between trusted workflow nodes",
      "nodes": [
        {"id": "source", "skill": "read_secret", "params": {}},
        {"id": "sink", "skill": "consume_secret", "depends_on": ["source"],
         "params": {"credential": {"$ref": {"node": "source", "output": "credential"}}}}
      ]
    }"""
    plan = validate_plan_json(raw_plan, registry)
    workspace = Workspace(tmp_path / "secret-workspaces", "plan-secret", min_free_disk_bytes=0)
    scope = TaskScope(
        "plan-secret", workspace, registry_windows,
        allowed_windows={"local": candidate.window_id},
        initial_application_id=None,
        application_independent_nodes={"source", "sink"},
    )
    state = StateStore(tmp_path / "state.db")
    state.create_plan(plan, plan_id="plan-secret", registry=registry)
    policy = PolicyGate(registry, state)
    runtime = SkillRuntimeRegistry(registry)
    observed = []
    runtime.register("read_secret", 1, execute=lambda _ctx, _params: {"credential": "not-in-history"})
    runtime.register(
        "consume_secret", 1,
        execute=lambda ctx, _params: (observed.append(ctx.read_sensitive_param("credential")) or {}),
    )
    runtime.freeze()
    result = Executor(registry, state, policy, runtime).run(
        plan, plan_id="plan-secret", workspace=workspace, task_scope=scope,
    )
    assert result.status == "completed"
    assert observed == ["not-in-history"]
    checkpoint = workspace.read_bytes(".m26/checkpoint.json")
    assert b"not-in-history" not in checkpoint
    assert b"sv1:" not in checkpoint
    assert len(scope.secret_vault) == 0
