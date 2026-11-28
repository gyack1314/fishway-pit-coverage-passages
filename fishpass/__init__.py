"""鱼道过鱼观测服务。

模块划分：

* ``model``    场地拓扑、枚举与领域数据结构
* ``coverage`` 读头有效覆盖时序（applied/fault/health）与读时校验
* ``orders``   调档工单台账（tune/accepted/applied 两阶段确认）
* ``tracking`` 单尾鱼的逐次通过、折返与不可判断去向
* ``planner``  换档申请的干扰、盲区与在段个体保护评估
* ``engine``   汇总以上能力，处理消息、签出快照与事后更正
* ``store``    状态快照的原子落盘/读回
* ``server``   连续接入设备的 TCP 行协议服务
* ``cli``      回放、值守、回查命令行
"""

__all__ = ["engine", "model", "coverage", "orders", "tracking", "planner", "store", "server"]
__version__ = "1.0.0"
