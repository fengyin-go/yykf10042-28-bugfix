"""维修记录领域服务：确认维修按领件回执扣减备件库存，回执独立持久化、可按原单恢复。

扣减分两步落库，保证库房已交付的备件不因维修确认写失败而丢失：
1. 备件事务：按规格找到可领库存，原子扣减并把交付小票写进该备件的待领清单；
   同一维修单已存在小票时直接沿用历史回执，绝不重复扣减。
2. 维修事务：把维修单置为已确认，并回写领件回执号与领件状态。

库存为零时不发领件完成回执，维修单保持未受理，补货后可按原单继续办理。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService, safe_int
from app.store import store


class MaintenanceService(BaseModuleService):
    MODULE = "maintenance"
    ENTITY = "维修记录"
    OPERATION_TERM = "确认维修"
    LIST_FIELDS = [
        "维修日期", "维修内容", "更换部件", "维修人员", "登记编号", "负责人", "附注",
        "领件回执", "领件状态",
    ]
    REQUIRED_FIELDS = ["维修日期", "维修内容", "更换部件"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认维修": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    # ---------------------------------------------------------------- 登记

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super()._create_entry(values)
        if entry is not None:
            # 回执由确认动作发放，登记时一律从待处理开始，不采用表单提交值。
            entry["领件回执"] = ""
            entry["领件状态"] = "待处理" if str(entry.get("更换部件") or "").strip() else ""
        return entry, missing

    # ---------------------------------------------------------------- 动作

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        target = self.ACTION_RULES.get(action)
        if target != "已确认":
            return super().run_action(entry_id, action)
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        part = str(entry.get("更换部件") or "").strip()
        if not part:
            with store.edit(self.MODULE):
                return self._mark_confirmed(entry_id, action, None, reused=False)
        ticket, reused, reason = self._claim_spare(dict(entry), part)
        if ticket is None:
            return None, reason
        with store.edit(self.MODULE):
            return self._mark_confirmed(entry_id, action, ticket, reused)

    def _mark_confirmed(
        self,
        entry_id: int,
        action: str,
        ticket: dict[str, Any] | None,
        reused: bool,
    ) -> tuple[dict[str, Any] | None, str]:
        """第二步：回写维修单。必须在领件小票对上原维修单之后才能发完成回执。"""
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        entry["status"] = "已确认"
        entry["pending"] = False
        entry["abnormal"] = False
        if ticket is None:
            return entry, f"{self.ENTITY}已{action}"
        entry["领件回执"] = ticket["回执号"]
        entry["领件状态"] = "已领取"
        detail = f"{ticket['备件名称']}/{ticket['规格型号']} ×{ticket['数量']}"
        if reused:
            return entry, f"{self.ENTITY}已{action}（沿用历史领件回执 {ticket['回执号']}：{detail}）"
        return entry, f"{self.ENTITY}已{action}，领件回执 {ticket['回执号']}（{detail}）"

    # ---------------------------------------------------------------- 领件扣减

    @staticmethod
    def _receipt_no(entry_id: int) -> str:
        """每张原维修单对应唯一回执号，重进原单即可查到这笔扣减。"""
        return f"PICK-MAIN-{entry_id:04d}"

    def _claim_spare(
        self, entry: dict[str, Any], part: str
    ) -> tuple[dict[str, Any] | None, bool, str]:
        """第一步（独立备件事务）：为原维修单锁定一件备件并留下交付小票。

        返回 (小票, 是否沿用历史回执, 失败原因)。小票随备件库立即落库，
        即使随后维修确认写失败，已交付的备件也不会重新变成可领。
        """
        entry_id = int(entry["id"])
        with store.edit("sparepart"):
            rows = store.rows("sparepart")
            existing = self._find_ticket(rows, entry)
            if existing is not None:
                return existing, True, ""
            spare = self._pick_spare(rows, part)
            if spare is None:
                return None, False, (
                    f"备件「{part}」库存为零，{self.ENTITY}未受理领件，"
                    "未发放领件回执；补货后可按原单继续办理"
                )
            spare["现有数量"] = safe_int(spare.get("现有数量")) - 1
            ticket = {
                "回执号": self._receipt_no(entry_id),
                "维修单id": entry_id,
                "维修单号": str(entry.get("登记编号") or ""),
                "备件名称": str(spare.get("备件名称") or ""),
                "规格型号": str(spare.get("规格型号") or ""),
                "数量": 1,
                "状态": "已领取",
            }
            pending = spare.get("待领清单")
            if not isinstance(pending, list):
                pending = []
                spare["待领清单"] = pending
            pending.append(ticket)
            return dict(ticket), False, ""

    def _find_ticket(self, rows: list[dict[str, Any]], entry: dict[str, Any]) -> dict[str, Any] | None:
        """按原维修单找回已交付的小票：维修确认失败重办时不重复扣减。"""
        entry_id = int(entry["id"])
        reg_no = str(entry.get("登记编号") or "").strip()
        receipt_no = self._receipt_no(entry_id)
        for row in rows:
            tickets = row.get("待领清单")
            if not isinstance(tickets, list):
                continue
            for ticket in tickets:
                if not isinstance(ticket, dict):
                    continue
                if ticket.get("维修单id") == entry_id:
                    return dict(ticket)
                if reg_no and str(ticket.get("维修单号") or "").strip() == reg_no:
                    return dict(ticket)
                if str(ticket.get("回执号") or "").strip() == receipt_no:
                    return dict(ticket)
        return None

    @staticmethod
    def _match_score(row: dict[str, Any], part: str) -> int | None:
        """按请求的规格匹配库存行：规格型号精确 > 名称精确 > 规格包含 > 名称包含。"""
        name = str(row.get("备件名称") or "").strip()
        spec = str(row.get("规格型号") or "").strip()
        if spec and spec == part:
            return 0
        if name and name == part:
            return 1
        if spec and spec in part:
            return 2
        if name and name in part:
            return 3
        return None

    def _pick_spare(self, rows: list[dict[str, Any]], part: str) -> dict[str, Any] | None:
        """在匹配规格的已确认库存行里选一行真实可领的；只动这一行，另一同名型号保持原数。"""
        candidates = []
        for row in rows:
            if row.get("status") != "已确认":
                continue
            score = self._match_score(row, part)
            if score is None:
                continue
            candidates.append((score, safe_int(row.get("id")), row))
        candidates.sort(key=lambda item: (item[0], item[1]))
        for _, _, row in candidates:
            if safe_int(row.get("现有数量")) > 0:
                return row
        return None
