"""双供应商谷豆配套的来源配对、推荐与领粮凭条。

对应谜面（甲乙两家都供谷和豆）：

* 谷×豆必须列齐四种来源搭配，历史清单漏了「乙谷配甲豆」(B 谷 + A 豆)。
* 四口之家：甲谷两小袋够吃但下次开站前到期（临期不可发）；乙谷一大袋够，
  可发时按袋数排序，优先「少拎一袋」。
* 领粮凭条写准实发批号和袋数。
* 封存（quarantine）一批后，新单避开该批。
* 同一户（intake）重试不重复扣粮：线程安全的幂等台账。

本模块只依赖标准库，复用 ``app.domain.nutrition`` 的取整袋数与临期规则。
"""
from dataclasses import dataclass, field
from itertools import product
from threading import RLock

from .nutrition import Lot

# 两家供应商：甲 = jia(A)，乙 = yi(B)；各供谷(grain)、豆(pulse)。
# 每种货各登记 32 批（lot_index 1..32），货本身不变，批号只用于追溯。
SUPPLIERS = ("jia", "yi")
FAMILIES = ("grain", "pulse")
BATCHES_PER_LOT = 32

# 四口之家，领取日 20；min_days=2 表示下次开站前到期的批次不可发。
HOUSEHOLD = {"people": 4, "day": 20}
MIN_SHELF_DAYS = 2

# 甲谷：小袋，每袋 2 人份，4 人需 2 袋；best_before=21 → 只剩 1 天，临期。
# 乙谷：大袋，每袋 4 人份，4 人只需 1 袋（少拎一袋）；保质期充裕。
# 甲豆/乙豆均为可发的正常批次。
LOT_SPECS = [
    {"supplier": "jia", "family": "grain", "label": "甲谷·小袋糙米",
     "per_bag": 2, "best_before": 21},
    {"supplier": "yi", "family": "grain", "label": "乙谷·大袋小米",
     "per_bag": 4, "best_before": 30},
    {"supplier": "jia", "family": "pulse", "label": "甲豆·小袋扁豆",
     "per_bag": 2, "best_before": 29},
    {"supplier": "yi", "family": "pulse", "label": "乙豆·大袋豌豆",
     "per_bag": 4, "best_before": 33},
]


def lot_id(supplier, family, index):
    """生成可追溯批号，例如 jia-grain-07。index 取 1..32。"""
    if not 1 <= index <= BATCHES_PER_LOT:
        raise ValueError("batch index out of registration range")
    return f"{supplier}-{family}-{index:02d}"


def build_lots():
    """把每种货拆成 32 批登记；同货各批属性一致，批号各不相同。"""
    rows = []
    for spec in LOT_SPECS:
        for index in range(1, BATCHES_PER_LOT + 1):
            rows.append({
                "id": lot_id(spec["supplier"], spec["family"], index),
                "kind": "lot",
                "family": spec["family"],
                "label": spec["label"],
                "supplier": spec["supplier"],
                "diet": ["plant"],
                "allergens": [],
                "cross": [],
                "per_bag": spec["per_bag"],
                "stock": 100,
                "best_before": spec["best_before"],
                "state": "open",
            })
    return rows


def _open_rows(rows, family):
    return sorted((row for row in rows
                   if row.get("family") == family and row.get("state") == "open"),
                  key=lambda row: row["id"])


def source_manifest(rows):
    """四栏配套清单：谷、豆按供应商做完整笛卡尔积，恰好四种来源搭配。

    每一栏记录该来源组合下可发的全部批号配对（同货各 32 批，共 1024 对）。
    """
    columns = []
    for grain_supplier, pulse_supplier in product(SUPPLIERS, SUPPLIERS):
        grains = [row for row in _open_rows(rows, "grain")
                  if row["supplier"] == grain_supplier]
        pulses = [row for row in _open_rows(rows, "pulse")
                  if row["supplier"] == pulse_supplier]
        lot_pairs = [
            {"id": f"{grain['id']}+{pulse['id']}",
             "grain_lot": grain["id"], "pulse_lot": pulse["id"]}
            for grain, pulse in product(grains, pulses)
        ]
        columns.append({
            "source": f"{grain_supplier}-grain+{pulse_supplier}-pulse",
            "grain_supplier": grain_supplier,
            "pulse_supplier": pulse_supplier,
            "lot_pairs": lot_pairs,
        })
    return columns


def legacy_source_manifest(rows):
    """有缺陷的历史清单：漏掉「乙谷配甲豆」这一栏来源搭配。

    旧登记逻辑在交叉来源处写了同向过滤，把 yi 谷 + jia 豆的整栏丢了。
    保留它是为了在测试里固定住该缺陷，并由 :func:`source_manifest` 修正。
    """
    return [
        column for column in source_manifest(rows)
        if not (column["grain_supplier"] == "yi"
                and column["pulse_supplier"] == "jia")
    ]


def missing_sources(rows):
    """完整清单相对历史清单缺失的来源搭配（应恰好为乙谷+甲豆）。"""
    legacy = {(c["grain_supplier"], c["pulse_supplier"])
              for c in legacy_source_manifest(rows)}
    full = {(c["grain_supplier"], c["pulse_supplier"])
            for c in source_manifest(rows)}
    return sorted(full - legacy)


@dataclass(frozen=True)
class _House:
    people: int
    day: int
    diet: str = "plant"
    avoid: frozenset = frozenset()


def _eligible_lot(row, people, day):
    """复用营养规则：临期（剩余天数 < MIN_SHELF_DAYS）或封存的批次不可发。"""
    if row.get("state") != "open":
        return None
    return Lot.from_row(row, _House(people, day),
                        {"min_days": MIN_SHELF_DAYS, "max_bags": 5,
                         "allergies": ("peanut", "wheat", "soy")})


@dataclass(frozen=True)
class Recommendation:
    pair_id: str
    grain_lot: str
    pulse_lot: str
    grain_supplier: str
    pulse_supplier: str
    total_bags: int
    lines: tuple


def recommend(rows, people=HOUSEHOLD["people"], day=HOUSEHOLD["day"]):
    """推荐一套可发配套。

    先剔除封存与临期批次，再在可发组合中按总袋数升序（少拎一袋优先）、
    其次按最近保质期、批号稳定排序，取第一套。
    """
    usable = {}
    for row in rows:
        if row.get("kind") != "lot" or row.get("family") not in FAMILIES:
            continue
        lot = _eligible_lot(row, people, day)
        if lot is not None:
            usable[row["id"]] = lot
    options = []
    for grain_id, grain in sorted(usable.items()):
        if grain.row["family"] != "grain":
            continue
        for pulse_id, pulse in sorted(usable.items()):
            if pulse.row["family"] != "pulse":
                continue
            total_bags = grain.bags + pulse.bags
            min_shelf = min(grain.remain_days, pulse.remain_days)
            options.append((total_bags, -min_shelf, grain_id, pulse_id, grain, pulse))
    if not options:
        return None
    _, _, grain_id, pulse_id, grain, pulse = min(options, key=lambda item: item[:4])
    lines = tuple(_receipt_line(lot) for lot in (grain, pulse))
    return Recommendation(
        pair_id=f"{grain_id}+{pulse_id}",
        grain_lot=grain_id, pulse_lot=pulse_id,
        grain_supplier=grain.row["supplier"], pulse_supplier=pulse.row["supplier"],
        total_bags=grain.bags + pulse.bags, lines=lines,
    )


def _receipt_line(lot):
    """凭条一行：实发批号与袋数（袋数按人数/每袋人份向上取整）。"""
    return {
        "lot_id": lot.row["id"],
        "label": lot.row["label"],
        "supplier": lot.row["supplier"],
        "family": lot.row["family"],
        "bags": lot.bags,
        "servings": lot.servings,
    }


def build_receipt(intake, recommendation):
    """生成领粮凭条：写准实发批号和袋数。"""
    if recommendation is None:
        raise ValueError("no eligible pair to issue")
    return {
        "intake": intake,
        "pair_id": recommendation.pair_id,
        "total_bags": recommendation.total_bags,
        "lines": list(recommendation.lines),
    }


@dataclass
class IssueLedger:
    """线程安全的发放台账：同一 intake 重试只扣一次粮。"""
    rows: list
    _stock: dict = field(default_factory=dict, init=False)
    _receipts: dict = field(default_factory=dict, init=False)
    _lock: RLock = field(default_factory=RLock, init=False, repr=False)

    def __post_init__(self):
        for row in self.rows:
            self._stock[row["id"]] = row["stock"]

    def issue(self, intake, recommendation):
        """发放并原子扣减；同 intake 重放返回原凭条，库存不二次扣减。"""
        receipt = build_receipt(intake, recommendation)
        with self._lock:
            previous = self._receipts.get(intake)
            if previous is not None:
                return {"receipt": previous, "already_issued": True,
                        "deducted": False}
            for line in receipt["lines"]:
                lot_id = line["lot_id"]
                if self._stock.get(lot_id, 0) < line["bags"]:
                    raise ValueError(f"insufficient stock for {lot_id}")
            for line in receipt["lines"]:
                self._stock[line["lot_id"]] -= line["bags"]
            self._receipts[intake] = receipt
            return {"receipt": receipt, "already_issued": False, "deducted": True}

    def stock_of(self, lot_id):
        with self._lock:
            return self._stock[lot_id]

    def receipts(self):
        with self._lock:
            return dict(self._receipts)


def quarantine(rows, lot_id):
    """封存一批：返回新清单，该批 state 置为 quarantined，后续新单避开。"""
    updated = []
    hit = False
    for row in rows:
        if row["id"] == lot_id:
            if row.get("state") != "open":
                raise ValueError("lot already removed from issue")
            updated.append({**row, "state": "quarantined", "cause": "seal_failure"})
            hit = True
        else:
            updated.append(row)
    if not hit:
        raise ValueError("unknown lot id")
    return updated
