"""主仆模式的第二段：主电脑把「文本」变成从电脑上的一段音频。

与 ``handoff`` 的分工要说清楚，否则两个包会越长越像：

- ``handoff`` 只搬文件（程序、模型、音色、数据库快照），收完就 `done`，两台各跑各的。
- ``dispatch`` 才搬活：主端把待生成的文本切成任务放进池子，从机认领、在**本机**
  用自己的模型跑，只把 wav 回传。

因此从机必须先把资产交接完。否则它的音色指纹与主端的 ``voice_id`` 对不上，
这时候要报 ``DISPATCH_VOICE_MISMATCH``，而不是让从机拿别的音色念一遍——
用户听到的会是「声音变了」，却没有任何一行字告诉他为什么。
"""

from .agent import Agent
from .hub import MasterHub
from .protocol import PROTOCOL

__all__ = ["Agent", "MasterHub", "PROTOCOL"]
