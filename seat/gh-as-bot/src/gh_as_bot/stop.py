class StoppedError(Exception):
    def __init__(self, what_failed: str, what_to_do: str) -> None:
        super().__init__(f"{what_failed}. {what_to_do}")
