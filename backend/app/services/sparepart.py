"""备件管理领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

备件行额外持有「待领清单」：维修确认领件时写入的交付小票（回执号、原维修单、
规格型号、数量、状态）。仓管据此核对每件备件是被哪笔维修占用，还是仍可领。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService


class SparepartService(BaseModuleService):
    MODULE = "sparepart"
    ENTITY = "备件"
    OPERATION_TERM = "确认备件"
    ACTION_HOLD = None
    LIST_FIELDS = ["备件名称", "规格型号", "现有数量", "安全存量", "登记编号", "负责人", "附注", "待领清单"]
    REQUIRED_FIELDS = ["备件名称", "规格型号", "现有数量"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认备件": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super()._create_entry(values)
        if entry is not None:
            # 待领清单只由维修领件动作回写，登记时一律从空清单开始。
            entry["待领清单"] = []
        return entry, missing
