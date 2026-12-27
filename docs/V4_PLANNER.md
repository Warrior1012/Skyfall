# V4 Local Planner (M9)

## Trust boundary

`ConstrainedPlanner` asks an injected local Ollama generator for a proposed
JSON plan. It returns a `ValidatedPlan` only after `validate_plan_json`
accepts every node, parameter, dependency, type, and registry reference.

The planner does not execute skills, create approvals, assign risk, set taint,
or mark outputs verified. It never repairs malformed model output and never
falls back to a cloud provider. The caller should inject only
`LLMProvider.ollama_generate`, not `cloud_chat`.

## Model constraints

- Local Ollama only; default model and endpoint remain controlled by
  `config.py` / existing environment configuration.
- Output is limited to 2,048 tokens maximum (default 1,024).
- Prompt catalog is built only from the frozen registry and omits risk,
  permission, approval, and implementation details.
- Model output is bounded by the strict 64 KiB plan validator.
- Markdown fences, commentary, duplicate keys, unknown skills, invalid
  parameters, unsupported dependencies, and authority fields are rejected.
- The returned objective must exactly match the user's original text.

## Deliberate limitation

This milestone is a planning library, not a user-facing autonomous mode. A
host still needs to present the proposed plan, persist it, obtain approvals
through `PolicyGate`, and explicitly call the executor. The planner cannot
start execution on its own.
