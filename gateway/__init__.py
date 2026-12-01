"""现场网关与支持端联调服务。

全部基于合成设备消息与本地授权目录运行，只依赖 Python 3.11 标准库。
模块划分：

- ``model``       领域模型与原因码
- ``directory``   站点目录、授权台账与转换版本
- ``waveforms``   合成波形、保留期与覆盖区间
- ``quota``       计算槽与上传额度
- ``credentials`` 按用途与受领人绑定的交付凭据
- ``planning``    分段、桶内匿名计数、扩围与披露布局控制
- ``engine``      事件复放、状态机与重判
- ``service``     装配、工单视图与套接字入口
"""

from .model import (
    MaterialStatus,
    Range,
    Reason,
    RequestStatus,
    StatKind,
)

__all__ = [
    "MaterialStatus",
    "Range",
    "Reason",
    "RequestStatus",
    "StatKind",
]
