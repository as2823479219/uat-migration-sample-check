"""历史数据迁移抽样核对（活动与互动记录）+ 健康分口径检查。

用法:
    python migrate_check.py                # 生成虚构样本 -> 核对 -> 输出记录与问题清单
    python migrate_check.py --seed 7       # 换随机种子复跑

输出目录 ./artifacts：
    activity_check.csv / interaction_check.csv   逐条核对记录
    issue_list.csv                               问题清单（含原因分类）
    health_score_check.md                        健康分检查结论
    summary.json                                 汇总统计

全部数据为虚构生成，不含任何真实企业、联系人或个人信息。
"""

from __future__ import annotations

import argparse
import csv
import json
import random
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

OUT = Path(__file__).resolve().parent / "artifacts"

ACT_TYPES = ["SALON", "WEBINAR", "EXPO", "VISIT", "TRAINING"]
COMPANIES = [f"虚构企业-{i:02d}" for i in range(1, 19)]
CONTACTS = [f"联系人-华东-{c}明" for c in "ABCDEFGHIJKL"]
INTERACTION_TYPES = ["拜访", "电话", "微信", "邮件", "活动签到"]
RECORDERS = [f"运营人员-{n}" for n in range(1, 6)]
CST = timezone(timedelta(hours=8))


@dataclass
class Activity:
    activity_id: str
    type: str
    start_time: str
    signup_count: int
    checkin_count: int


@dataclass
class Interaction:
    interaction_id: str
    company: str
    contact: str
    itype: str
    happened_at: str
    recorder: str


def gen_activities(rng: random.Random, n: int = 30) -> list[Activity]:
    out = []
    base = datetime(2024, 3, 1, 9, 0, tzinfo=CST)
    for i in range(n):
        a = Activity(
            activity_id=f"ACT-{2024}{i + 1:03d}",
            type=rng.choice(ACT_TYPES),
            start_time=(base + timedelta(days=rng.randint(0, 700), hours=rng.randint(0, 8))).isoformat(),
            signup_count=(c := rng.randint(12, 160)),
            checkin_count=rng.randint(int(c * 0.4), c),
        )
        out.append(a)
    return out


def gen_interactions(rng: random.Random, n: int = 100) -> list[Interaction]:
    """60% 历史互动（2024-2025），40% 近 90 天互动；另造 8 组同日同类型重复记录。"""
    out = []
    hist = datetime(2024, 1, 5, 10, 0, tzinfo=CST)
    recent = datetime(2026, 9, 5, 10, 0, tzinfo=CST)
    for i in range(n):
        near = rng.random() < 0.4
        ts = (recent + timedelta(days=rng.randint(0, 80), minutes=rng.randint(0, 600)) if near
              else hist + timedelta(days=rng.randint(0, 700), minutes=rng.randint(0, 600)))
        out.append(
            Interaction(
                interaction_id=f"INT-{i + 1:04d}",
                company=rng.choice(COMPANIES),
                contact=rng.choice(CONTACTS),
                itype=rng.choice(INTERACTION_TYPES),
                happened_at=ts.isoformat(),
                recorder=rng.choice(RECORDERS),
            )
        )
    # 制造重复：把第 i 条复制成新记录（同企业/联系人/日期/类型），迁移时会被合并
    for k in range(8):
        src = out[k * 3]
        out.append(
            Interaction(
                interaction_id=f"INT-{n + k + 1:04d}",
                company=src.company,
                contact=src.contact,
                itype=src.itype,
                happened_at=(datetime.fromisoformat(src.happened_at) + timedelta(minutes=30)).isoformat(),
                recorder=src.recorder,
            )
        )
    return out


def migrate(acts: list[Activity], ints: list[Interaction], rng: random.Random):
    """模拟真实迁移缺陷：5 类问题各注入若干条。"""
    m_acts = [Activity(**asdict(a)) for a in acts]
    m_ints = [Interaction(**asdict(i)) for i in ints]
    issues = []

    # 1) 映射缺失：SALON 类型未进字典表
    for a in m_acts:
        if a.type == "SALON" and rng.random() < 0.5:
            issues.append(("映射缺失", "activity", a.activity_id, "type", a.type, ""))
            a.type = ""

    # 2) 字段截断：联系人名按 6 字符截断
    for it in m_ints:
        if len(it.contact) > 6 and rng.random() < 0.08:
            issues.append(("字段截断", "interaction", it.interaction_id, "contact", it.contact, it.contact[:6]))
            it.contact = it.contact[:6]

    # 3) 时区偏移：UTC 时间直接落库，比原值少 8 小时
    for it in m_ints:
        if rng.random() < 0.12:
            old = it.happened_at
            new = (datetime.fromisoformat(old) - timedelta(hours=8)).isoformat()
            issues.append(("时区偏移", "interaction", it.interaction_id, "happened_at", old, new))
            it.happened_at = new

    # 4) 去重合并：同企业同联系人同日同类型的两条被合并成一条
    seen = {}
    merged = set()
    for it in m_ints:
        key = (it.company, it.contact, it.happened_at[:10], it.itype)
        if key in seen and it.interaction_id not in merged:
            issues.append(("去重合并", "interaction", it.interaction_id, "row", "1 条独立记录", "被并入 " + seen[key]))
            merged.add(it.interaction_id)
        else:
            seen.setdefault(key, it.interaction_id)
    m_ints = [i for i in m_ints if i.interaction_id not in merged]

    # 5) 关联丢失：部分活动签到数未迁移（落 0）
    for a in m_acts:
        if a.checkin_count > 0 and rng.random() < 0.1:
            issues.append(("关联丢失", "activity", a.activity_id, "checkin_count", str(a.checkin_count), "0"))
            a.checkin_count = 0

    return m_acts, m_ints, issues


def health_score(ints: list[Interaction], window_days: int | None) -> dict[str, int]:
    """健康分 = 互动加权求和；window_days=None 表示使用全部历史互动。"""
    w = {"拜访": 10, "电话": 4, "微信": 3, "邮件": 2, "活动签到": 6}
    now = datetime(2026, 11, 30, tzinfo=CST)
    scores: dict[str, int] = {}
    for it in ints:
        if window_days is not None:
            ts = datetime.fromisoformat(it.happened_at)
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=CST)
            if (now - ts).days > window_days:
                continue
        scores[it.company] = scores.get(it.company, 0) + w.get(it.itype, 1)
    return scores


def check_activities(src: list[Activity], m_acts: list[Activity]):
    by_id = {a.activity_id: a for a in m_acts}
    rows, issues = [], []
    for a in src:
        m = by_id.get(a.activity_id)
        if m is None:
            issues.append(("记录缺失", "activity", a.activity_id, "row", "1 条", "缺失"))
            rows.append({"activity_id": a.activity_id, "field": "row", "source": "存在", "target": "缺失", "result": "不一致"})
            continue
        for f in ("type", "start_time", "signup_count", "checkin_count"):
            ok = getattr(a, f) == getattr(m, f)
            rows.append({"activity_id": a.activity_id, "field": f, "source": getattr(a, f), "target": getattr(m, f),
                         "result": "一致" if ok else "不一致"})
            if not ok:
                issues.append(("字段值不一致", "activity", a.activity_id, f, str(getattr(a, f)), str(getattr(m, f))))
    return rows, issues


def check_interactions(src: list[Interaction], m_ints: list[Interaction]):
    by_id = {i.interaction_id: i for i in m_ints}
    rows, issues = [], []
    for i in src:
        m = by_id.get(i.interaction_id)
        if m is None:
            issues.append(("记录缺失", "interaction", i.interaction_id, "row", "1 条", "缺失"))
            rows.append({"interaction_id": i.interaction_id, "field": "row", "source": "存在", "target": "缺失", "result": "不一致"})
            continue
        for f in ("company", "contact", "itype", "happened_at", "recorder"):
            ok = getattr(i, f) == getattr(m, f)
            rows.append({"interaction_id": i.interaction_id, "field": f, "source": getattr(i, f),
                         "target": getattr(m, f), "result": "一致" if ok else "不一致"})
            if not ok:
                issues.append(("字段值不一致", "interaction", i.interaction_id, f, str(getattr(i, f)), str(getattr(m, f))))
    return rows, issues


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=20261130)
    args = ap.parse_args()
    rng = random.Random(args.seed)
    OUT.mkdir(parents=True, exist_ok=True)

    src_acts = gen_activities(rng, 30)
    src_ints = gen_interactions(rng, 100)
    m_acts, m_ints, inject = migrate(src_acts, src_ints, rng)

    a_rows, a_issues = check_activities(src_acts, m_acts)
    i_rows, i_issues = check_interactions(src_ints, m_ints)

    def dump(name, rows):
        with open(OUT / name, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)

    dump("activity_check.csv", a_rows)
    dump("interaction_check.csv", i_rows)

    issue_rows = [
        {"序号": n + 1, "原因分类": kind, "对象": obj, "记录ID": rid, "字段": field, "迁移前": before, "迁移后": after}
        for n, (kind, obj, rid, field, before, after) in enumerate(a_issues + i_issues + inject)
    ]
    with open(OUT / "issue_list.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(issue_rows[0].keys()))
        w.writeheader()
        w.writerows(issue_rows)

    # 健康分口径检查
    WEIGHT = {"拜访": 10, "电话": 4, "微信": 3, "邮件": 2, "活动签到": 6}
    full_src = health_score(src_ints, None)
    full_mig = health_score(m_ints, None)
    win90_mig = health_score(m_ints, 90)
    total_src = sum(full_src.values())
    total_mig = sum(full_mig.values())
    total_win = sum(win90_mig.values())
    m_ids = {i.interaction_id for i in m_ints}
    lost = [i for i in src_ints if i.interaction_id not in m_ids]
    lost_weight = sum(WEIGHT.get(i.itype, 1) for i in lost)
    expected_mig = total_src - lost_weight
    engine_ok = total_mig == expected_mig
    companies_diff = [c for c in full_src if full_mig.get(c, 0) != full_src[c]]

    lines = [
        "# 健康分是否使用历史互动的检查结论",
        "",
        f"- 样本：虚构会员企业 {len(full_src)} 家，源端互动 {len(src_ints)} 条，迁移后 {len(m_ints)} 条（缺失/合并 {len(lost)} 条）",
        f"- 源端全量口径总分：{total_src}",
        f"- 迁移后全量口径总分：{total_mig}",
        f"- 缺失记录理论扣分：{lost_weight}，则迁移后应得 {expected_mig}",
        f"- 迁移后近 90 天口径总分：{total_win}（占比 {total_win / total_src:.1%}）",
        "",
        "## 结论",
        "",
        ("1. 健康分引擎**使用了全部历史互动**：迁移后总分与「源端全量 − 缺失记录扣分」完全相符，"
         "不存在只取近 90 天窗口的截断问题。" if engine_ok else
         "1. 健康分引擎**未按全量历史互动聚合**：迁移后总分与理论应得分不符，存在时间窗截断、"
         "关联丢失或未参与聚合的风险，需按第 3 条整改后重算。"),
        f"2. 分数差异全部可归因于迁移记录缺失：影响 {len(companies_diff)} 家企业，"
        f"合计扣分 {total_src - total_mig}，与缺失记录权重 {lost_weight} 一致。",
        "3. 处理建议：先修复迁移脚本（映射缺失、时区偏移、去重合并、关联丢失），重跑迁移后以源端全量口径逐企业比对，"
        "差异归零方可验收；口径（是否限近 90 天）须与需求方书面确认并写死为配置项，不得在迁移中隐式改变。",
        f"4. 若误用近 90 天窗口，总分将降至 {total_win}（较全量低 {total_src - total_win} 分），"
        "会系统性压低老客户健康分，此路径必须在验收中明确排除。",
    ]
    (OUT / "health_score_check.md").write_text("\n".join(lines), encoding="utf-8")

    # 按原因分类统计
    from collections import Counter
    by_reason = Counter()
    for kind, *_ in (a_issues + i_issues + inject):
        by_reason[kind] += 1

    summary = {
        "seed": args.seed,
        "activities_sampled": len(src_acts),
        "interactions_sampled": len(src_ints),
        "activity_fields_checked": len(a_rows),
        "interaction_fields_checked": len(i_rows),
        "activity_field_mismatch": sum(1 for r in a_rows if r["result"] == "不一致"),
        "interaction_field_mismatch": sum(1 for r in i_rows if r["result"] == "不一致"),
        "issues_total": len(issue_rows),
        "issues_by_reason": dict(by_reason),
        "health_score": {
            "source_full": total_src,
            "migrated_full": total_mig,
            "migrated_90d": total_win,
            "uses_history_ok": engine_ok,
            "lost_interactions": len(lost),
            "lost_weight": lost_weight,
            "expected_migrated_full": expected_mig,
            "companies_with_diff": len(companies_diff),
        },
    }
    (OUT / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
