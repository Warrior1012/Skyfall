# V4 GPU Resource Policy

Status: implemented as a single-slot resource manager; hardware-specific probes
and model unload callbacks are injected by the application.

## Constraints

- The target laptop has an RTX 3050 with 6 GB VRAM and 16 GB system RAM.
- The default reservation ceiling is 4608 MiB, leaving headroom for the desktop,
  display driver and unrelated applications.
- Only one GPU-bound V4 skill may hold the slot. There is no fair queue and no
  concurrent GPU worker mode.
- A GPU skill must declare `requires_gpu=True` and `gpu_memory_mb >= 128`.
  The reservation is included in the frozen skill-registry digest.
- A CPU-only skill must declare `gpu_memory_mb=0`.
- A caller may inject a trusted VRAM probe. Without one, the manager enforces
  only the configured reservation ceiling; it does not claim to measure actual
  hardware free memory.
- On release, registered model unload callbacks run in reverse registration
  order. Ollama, Whisper, OCR or other model managers are integrated by
  registering explicit callbacks; this core has no mandatory GPU, CUDA, NVML
  or Ollama package dependency.

## Cleanup failure behavior

If any unload callback fails:
1. The active lease is released so the mutex cannot become permanently stuck.
2. The cleanup error is retained.
3. New GPU acquisitions fail with `GpuCleanupPendingError`.
4. The host must call `retry_cleanup()`; only after all callbacks succeed may
   a later GPU lease be acquired.

A cleanup failure prevents the executor from marking the GPU-bound node as
successfully completed. The node is classified according to its declared
side-effect and idempotency contract.

## Executor behavior

- A GPU-bound node is blocked if no `GpuLeaseManager` is configured.
- A lease is acquired only after policy approval and before the skill starts.
- The lease is exposed as `ExecutionContext.gpu_lease`.
- The lease is released before the node is persisted as completed.
- If the slot is busy or unavailable, execution pauses without invoking the
  skill. The user can retry after resources are available.
- This module does not automatically unload a model unless a trusted unloader
  callback has been registered.


## Optional local vision model

The hybrid UIA host has an optional Ollama vision fallback configured by
\`OLLAMA_VISION_MODEL\`. Its model name is empty by default. Vision requests
share one local GPU lease, defaulting to a 4096 MiB reservation under the
existing 4608 MiB ceiling, and use Ollama \`keep_alive=0\` so the VLM is not
intentionally kept resident after the request. The normal text planner also
uses \`keep_alive=0\`, so text planning and visual grounding are sequential.

\`OLLAMA_VISION_RESERVED_VRAM_MB\` can lower or raise the reservation within
the configured ceiling. When `nvidia-smi` is available on PATH, the Windows host also performs a
bounded free-VRAM query for GPU 0 before taking the lease. If the executable is
unavailable, the manager enforces only the configured reservation ceiling and
does not claim to have measured actual free memory.
Without an injected trusted probe, the manager only enforces its configured
budget. Do not infer that a particular vision model fits the RTX 3050 6 GB
from this reservation value; measure actual peak VRAM and latency on the
target Windows laptop before using the fallback on consequential tasks.
