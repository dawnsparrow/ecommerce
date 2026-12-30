class NotImplementedYet(Exception):
    """功能只有骨架、还没实现。任务执行到这里会进入“失败”，并把这句话记在任务上。"""

    def __init__(self, feature: str, hint: str = ""):
        super().__init__(f"「{feature}」还没有实现。{hint}".strip())
        self.feature = feature
