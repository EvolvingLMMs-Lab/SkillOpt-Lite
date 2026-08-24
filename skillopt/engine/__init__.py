"""ReflACT Engine -- the training runner.

Analogous to the Runner in mmengine: orchestrates the full training pipeline
including rollout, gradient computation, aggregation, optimization, and
evaluation.
"""
__all__ = ["ReflACTTrainer"]


def __getattr__(name: str):
    # Keep checkpoint utilities importable without eagerly importing model
    # backends and their optional dependencies.
    if name == "ReflACTTrainer":
        from skillopt.engine.trainer import ReflACTTrainer

        return ReflACTTrainer
    raise AttributeError(name)
