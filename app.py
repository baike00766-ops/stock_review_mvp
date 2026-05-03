import sqlite3
import re
import os
import shutil
import json
import gc
import time
from pathlib import Path
from datetime import date, datetime
from io import BytesIO, StringIO

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

APP_TITLE = "个人股票复盘工具"
BASE_DIR = Path(__file__).parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "stock_app_runtime.db"
BACKUP_DIR = DATA_DIR / "backups"
BACKUP_KEEP = 30  # 仅保留最近 N 份备份，避免无限增长
DATA_DIR.mkdir(exist_ok=True)
BACKUP_DIR.mkdir(exist_ok=True)

st.set_page_config(page_title=APP_TITLE, layout="wide")

PORTFOLIO_FIELD_ALIASES = {
    "stock_code": ["股票代码", "证券代码", "代码", "证券编号", "stock_code", "code", "symbol"],
    "stock_name": ["股票名称", "证券名称", "名称", "证券简称", "stock_name", "name"],
    "shares": ["持仓数量", "股票余额", "证券余额", "当前持仓", "可用数量", "数量", "shares", "volume"],
    "cost_price": ["成本价", "持仓成本价", "成本价格", "买入均价", "成本", "cost_price", "cost"],
    "current_price": ["当前价", "现价", "最新价", "市价", "收盘价", "current_price", "price"],
    "industry": ["行业", "所属行业", "industry"],
    "tag": ["标签", "策略标签", "tag"],
    "note": ["备注", "说明", "note"],
}

PORTFOLIO_REQUIRED_FIELDS = ["stock_code", "stock_name", "shares", "cost_price", "current_price"]
PAGES = ["首页", "持仓管理", "交易记录", "每日复盘", "个股逻辑卡", "风险提醒", "数据导出"]
NON_HOLDING_NAME_PATTERNS = [
    "合计",
    "总计",
    "资产合计",
    "人民币合计",
]

# 风险提醒默认阈值。所有阈值都可以在风险页面修改后写入 app_settings 表。
DEFAULT_RISK_THRESHOLDS = {
    "max_holdings": 20,         # 持仓数量超过此值告警
    "single_position_pct": 25.0,  # 单票仓位占比上限（%）
    "single_loss_pct": -10.0,    # 单票亏损告警阈值（%，负数）
    "industry_concentration_pct": 50.0,  # 单一行业仓位上限（%）
}

COLUMN_LABELS = {
    "id": "编号",
    "stock_code": "股票代码",
    "stock_name": "股票名称",
    "shares": "持仓数",
    "cost_price": "成本",
    "current_price": "现价",
    "market_value": "持仓市值",
    "cost_value": "持仓成本",
    "profit_loss": "持仓盈亏",
    "profit_loss_pct": "盈亏比例",
    "position_pct": "仓位占比",
    "industry": "行业",
    "tag": "标签",
    "note": "备注",
    "updated_at": "更新时间",
    "snapshot_date": "快照日期",
    "trade_date": "交易日期",
    "action": "方向",
    "price": "成交价",
    "amount": "成交金额",
    "trade_type": "交易类型",
    "reason": "交易理由",
    "plan": "后续计划",
    "created_at": "创建时间",
    "review_date": "复盘日期",
    "market_view": "市场判断",
    "operation_summary": "操作总结",
    "mistakes": "错误反思",
    "tomorrow_focus": "明日重点",
    "tomorrow_plan": "明日计划",
    "buy_reason": "买入逻辑",
    "hold_reason": "持有逻辑",
    "wrong_signal": "看错信号",
    "add_condition": "加仓条件",
    "reduce_condition": "减仓条件",
    "sell_condition": "清仓条件",
}

PROXY_ENV_KEYS = [
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "all_proxy",
]


def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA busy_timeout=5000")
    # 默认 WAL：崩溃/断电时已提交事务不会丢；用户可用环境变量覆盖
    journal_mode = os.environ.get("STOCK_REVIEW_SQLITE_JOURNAL_MODE", "WAL").upper()
    try:
        conn.execute(f"PRAGMA journal_mode={journal_mode}")
    except sqlite3.OperationalError:
        conn.execute("PRAGMA journal_mode=MEMORY")
    # WAL 下 NORMAL 比 FULL 快很多，且对断电安全足够
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


class without_proxy_env:
    """临时清理代理环境变量。某些本机代理占位会让 AKShare 请求全部失败。"""

    def __enter__(self):
        self.old_values = {key: os.environ.get(key) for key in PROXY_ENV_KEYS}
        for key in PROXY_ENV_KEYS:
            os.environ.pop(key, None)
        return self

    def __exit__(self, exc_type, exc, tb):
        for key, value in self.old_values.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        return False


def init_db():
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS portfolio (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stock_code TEXT NOT NULL UNIQUE,
                stock_name TEXT NOT NULL,
                shares REAL NOT NULL DEFAULT 0,
                cost_price REAL NOT NULL DEFAULT 0,
                current_price REAL NOT NULL DEFAULT 0,
                industry TEXT DEFAULT '',
                tag TEXT DEFAULT '',
                note TEXT DEFAULT '',
                updated_at TEXT NOT NULL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS portfolio_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                snapshot_date TEXT NOT NULL,
                stock_code TEXT NOT NULL,
                stock_name TEXT NOT NULL,
                shares REAL NOT NULL,
                cost_price REAL NOT NULL,
                current_price REAL NOT NULL,
                market_value REAL NOT NULL,
                profit_loss REAL NOT NULL,
                profit_loss_pct REAL NOT NULL,
                position_pct REAL NOT NULL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trade_date TEXT NOT NULL,
                stock_code TEXT NOT NULL,
                stock_name TEXT NOT NULL,
                action TEXT NOT NULL,
                shares REAL NOT NULL,
                price REAL NOT NULL,
                amount REAL NOT NULL,
                trade_type TEXT DEFAULT '',
                reason TEXT DEFAULT '',
                plan TEXT DEFAULT '',
                created_at TEXT NOT NULL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS daily_reviews (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                review_date TEXT NOT NULL UNIQUE,
                market_view TEXT DEFAULT '',
                operation_summary TEXT DEFAULT '',
                mistakes TEXT DEFAULT '',
                tomorrow_focus TEXT DEFAULT '',
                tomorrow_plan TEXT DEFAULT '',
                created_at TEXT NOT NULL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS stock_thesis (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stock_code TEXT NOT NULL UNIQUE,
                stock_name TEXT NOT NULL,
                buy_reason TEXT DEFAULT '',
                hold_reason TEXT DEFAULT '',
                wrong_signal TEXT DEFAULT '',
                add_condition TEXT DEFAULT '',
                reduce_condition TEXT DEFAULT '',
                sell_condition TEXT DEFAULT '',
                note TEXT DEFAULT '',
                updated_at TEXT NOT NULL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS stock_alias (
                stock_name TEXT PRIMARY KEY,
                stock_code TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS code_migration_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                old_code TEXT NOT NULL,
                new_code TEXT NOT NULL,
                stock_name TEXT DEFAULT '',
                merge_mode TEXT NOT NULL,
                preview_json TEXT DEFAULT '',
                result_json TEXT DEFAULT '',
                created_at TEXT NOT NULL
            )
            """
        )
        cur.execute("CREATE INDEX IF NOT EXISTS idx_portfolio_snapshots_date_code ON portfolio_snapshots (snapshot_date, stock_code)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_trades_date_code ON trades (trade_date, stock_code)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_portfolio_industry ON portfolio (industry)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_stock_alias_code ON stock_alias (stock_code)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_code_migration_log_old_new ON code_migration_log (old_code, new_code)")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def backup_db(reason: str = "manual"):
    """把当前数据库整体复制到 data/backups/，文件名带时间戳和原因。
    数据库不存在或为空时返回 None。
    使用 sqlite3 的 backup API，避免在写入过程中复制出半截文件。
    """
    if not DB_PATH.exists() or DB_PATH.stat().st_size == 0:
        return None
    safe_reason = re.sub(r"[^a-zA-Z0-9_\-]+", "_", reason)[:32] or "manual"
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = BACKUP_DIR / f"{timestamp}_{safe_reason}.db"
    src = sqlite3.connect(DB_PATH)
    try:
        dst = sqlite3.connect(target)
        try:
            dst.execute("PRAGMA journal_mode=MEMORY")
            dst.execute("PRAGMA synchronous=NORMAL")
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    _prune_backups()
    return target


def _prune_backups():
    """只保留最近 BACKUP_KEEP 份，多余的按 mtime 删除。"""
    backups = sorted(BACKUP_DIR.glob("*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in backups[BACKUP_KEEP:]:
        try:
            old.unlink()
        except OSError:
            pass


def list_backups():
    """返回备份列表，按时间倒序。每项是 (Path, datetime, reason, size_bytes)。"""
    items = []
    for p in BACKUP_DIR.glob("*.db"):
        stat = p.stat()
        # 文件名形如 20260102-153045_import.db
        parts = p.stem.split("_", 1)
        reason = parts[1] if len(parts) == 2 else ""
        items.append((p, datetime.fromtimestamp(stat.st_mtime), reason, stat.st_size))
    items.sort(key=lambda x: x[1], reverse=True)
    return items


def restore_db(backup_path):
    """从指定备份恢复数据库。恢复前会先把当前数据库再备份一次（reason=before_restore），
    便于"恢复后又后悔"的情况。返回 before_restore 备份路径。
    """
    backup_path = Path(backup_path)
    if not backup_path.exists():
        raise FileNotFoundError(f"备份文件不存在：{backup_path}")
    safety = backup_db("before_restore")
    gc.collect()
    time.sleep(0.1)

    temp_target = DB_PATH.with_name(f"{DB_PATH.name}.restore_tmp")
    shutil.copyfile(backup_path, temp_target)
    try:
        os.replace(temp_target, DB_PATH)
    finally:
        if temp_target.exists():
            try:
                temp_target.unlink()
            except OSError:
                pass

    # 覆盖成功后再清理 WAL/SHM 边文件，避免复制失败时破坏当前库。
    for suffix in ("-wal", "-shm", "-journal"):
        side = DB_PATH.with_name(DB_PATH.name + suffix)
        if side.exists():
            try:
                side.unlink()
            except OSError:
                pass
    return safety


def normalize_alias_name(value):
    """把券商/OCR 里的名称做轻量归一化，降低空格、括号、后缀导致的匹配失败。"""
    text = clean_text(value)
    text = re.sub(r"\s+", "", text)
    text = text.replace("（", "(").replace("）", ")")
    text = re.sub(r"\((A|H|港股|沪|深|京)\)$", "", text, flags=re.IGNORECASE)
    text = re.sub(r"(A股|港股)$", "", text, flags=re.IGNORECASE)
    text = re.sub(r"基金$", "", text)
    return text


def is_non_holding_row(stock_name, stock_code="", shares=0):
    """过滤券商导出/OCR 中的汇总行，避免写进 portfolio。"""
    name = normalize_alias_name(stock_name)
    code = normalize_alias_name(stock_code)
    if not name and not code:
        return True
    merged = f"{name}{code}"
    if any(token in merged for token in NON_HOLDING_NAME_PATTERNS):
        return True
    if shares <= 0 and any(token in merged for token in ("合计", "总计")):
        return True
    return False


def etf_base_alias_name(value):
    text = normalize_alias_name(value)
    for token in ("ETF", "LOF"):
        idx = text.upper().find(token)
        if idx >= 0:
            return text[:idx + len(token)]
    return ""


def convertible_bond_alias_names(value):
    """给可转债生成常见券商显示别名，例如“斯达转债”也匹配“斯达发债”。"""
    text = normalize_alias_name(value)
    aliases = {text} if text else set()
    if text.endswith("转债"):
        aliases.add(text[:-2] + "发债")
        aliases.add(text[:-2] + "配债")
    return aliases


def load_alias_map():
    """读取 stock_alias 表，返回 {名称: 代码} 字典，同时加入归一化名称键。"""
    try:
        df = read_sql("SELECT stock_name, stock_code FROM stock_alias")
    except Exception:
        return {}
    if df.empty:
        return {}
    alias_map = {}
    etf_base_candidates = {}
    for _, r in df.iterrows():
        name = clean_text(r["stock_name"])
        code = clean_stock_code(r["stock_code"])
        if not name or not code:
            continue
        alias_map[name] = code
        alias_map[normalize_alias_name(name)] = code
        for cb_name in convertible_bond_alias_names(name):
            alias_map[cb_name] = code
        base_name = etf_base_alias_name(name)
        if base_name:
            etf_base_candidates.setdefault(base_name, set()).add(code)
    for base_name, codes in etf_base_candidates.items():
        if len(codes) == 1:
            alias_map[base_name] = next(iter(codes))
    return alias_map


def upsert_alias(stock_name: str, stock_code: str):
    """新增或更新一条 名称→代码 映射。空值不写。"""
    name = clean_text(stock_name)
    code = clean_stock_code(stock_code)
    if not name or not code or name == code:
        return False
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    exec_sql(
        """
        INSERT INTO stock_alias (stock_name, stock_code, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(stock_name) DO UPDATE SET
            stock_code=excluded.stock_code,
            updated_at=excluded.updated_at
        """,
        [name, code, now],
    )
    return True


def get_setting(key: str, default=None):
    """从 app_settings 读一个字符串。读不到返回 default。"""
    try:
        df = read_sql("SELECT value FROM app_settings WHERE key=?", [key])
    except Exception:
        return default
    if df.empty:
        return default
    return df["value"].iloc[0]


def set_setting(key: str, value):
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    exec_sql(
        """
        INSERT INTO app_settings (key, value, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET
            value=excluded.value,
            updated_at=excluded.updated_at
        """,
        [key, str(value), now],
    )


def get_risk_thresholds():
    """读取四个风险阈值，落库的覆盖默认值。"""
    out = {}
    for key, default in DEFAULT_RISK_THRESHOLDS.items():
        raw = get_setting(f"risk.{key}")
        if raw is None:
            out[key] = default
        else:
            try:
                out[key] = int(float(raw)) if isinstance(default, int) else float(raw)
            except (TypeError, ValueError):
                out[key] = default
    return out


def looks_like_real_code(code: str) -> bool:
    """判断字符串是否像真实股票代码：纯数字、或带常见后缀（.SH/.SZ/.BJ/.HK 等）。
    用于区分"截图导入时把名称当临时代码"的场景。
    """
    if not code:
        return False
    text = str(code).strip().upper()
    # 6 位 A 股代码、5 位港股代码（带或不带后缀）
    return bool(re.fullmatch(r"\d{4,6}(\.(SH|SZ|BJ|HK|US))?", text))


def read_sql(query, params=None):
    conn = get_conn()
    try:
        return pd.read_sql_query(query, conn, params=params or [])
    finally:
        conn.close()


def exec_sql(query, params=None):
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(query, params or [])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def portfolio_df():
    df = read_sql("SELECT * FROM portfolio ORDER BY stock_code")
    if df.empty:
        return df
    df["market_value"] = df["shares"] * df["current_price"]
    df["cost_value"] = df["shares"] * df["cost_price"]
    df["profit_loss"] = df["market_value"] - df["cost_value"]
    df["profit_loss_pct"] = df.apply(
        lambda r: 0 if r["cost_value"] == 0 else r["profit_loss"] / r["cost_value"] * 100,
        axis=1,
    )
    total_mv = df["market_value"].sum()
    df["position_pct"] = df["market_value"].apply(lambda x: 0 if total_mv == 0 else x / total_mv * 100)
    return df


def upsert_portfolio(row):
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    stock_code = str(row.get("stock_code", "")).strip()
    stock_name = str(row.get("stock_name", "")).strip()
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO portfolio
            (stock_code, stock_name, shares, cost_price, current_price, industry, tag, note, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(stock_code) DO UPDATE SET
                stock_name=excluded.stock_name,
                shares=excluded.shares,
                cost_price=excluded.cost_price,
                current_price=excluded.current_price,
                industry=excluded.industry,
                tag=excluded.tag,
                note=excluded.note,
                updated_at=excluded.updated_at
            """,
            (
                stock_code,
                stock_name,
                float(row.get("shares", 0) or 0),
                float(row.get("cost_price", 0) or 0),
                float(row.get("current_price", 0) or 0),
                str(row.get("industry", "")).strip(),
                str(row.get("tag", "")).strip(),
                str(row.get("note", "")).strip(),
                now,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    # 用户填写了真实代码（不是用名称占位），就把"名称→代码"学进别名表
    if looks_like_real_code(stock_code) and stock_name and stock_name != stock_code:
        upsert_alias(stock_name, stock_code)


def normalize_col_name(value):
    return str(value).strip().lower().replace(" ", "").replace("_", "")


def guess_portfolio_mapping(columns):
    normalized = {normalize_col_name(col): col for col in columns}
    mapping = {}
    for field, aliases in PORTFOLIO_FIELD_ALIASES.items():
        mapping[field] = ""
        for alias in aliases:
            matched = normalized.get(normalize_col_name(alias))
            if matched:
                mapping[field] = matched
                break
    return mapping


def clean_stock_code(value):
    if pd.isna(value):
        return ""
    text = str(value).strip()
    if text.endswith(".0"):
        text = text[:-2]
    return text


def clean_text(value):
    if pd.isna(value):
        return ""
    return str(value).strip()


def clean_number(value):
    if pd.isna(value):
        return 0.0
    text = str(value).strip()
    # 去掉常见的非数字字符
    for token in [",", "，", "%", "元", "股", "+", " "]:
        text = text.replace(token, "")
    # 处理「万」「亿」单位（例如「3.5万」「1.2亿」）
    multiplier = 1.0
    if text.endswith("万"):
        multiplier = 10000.0
        text = text[:-1]
    elif text.endswith("亿"):
        multiplier = 100000000.0
        text = text[:-1]
    number = pd.to_numeric(text, errors="coerce")
    if pd.isna(number):
        return 0.0
    return float(number) * multiplier


def split_condition_lines(text):
    if not text or pd.isna(text):
        return []
    normalized = str(text).replace("；", "\n").replace(";", "\n")
    return [line.strip() for line in normalized.splitlines() if line.strip()]


def extract_first_number(text):
    match = re.search(r"(-?\d+(?:\.\d+)?)", text)
    return None if not match else float(match.group(1))


def parse_condition_line(text, default_price_op=None):
    number = extract_first_number(text)
    if number is None:
        return None

    percent_keywords = ["盈利", "收益", "利润", "浮盈", "赚", "亏损", "回撤", "亏", "跌幅"]
    if "%" in text and any(token in text for token in percent_keywords):
        if any(token in text for token in ["亏损", "回撤", "亏", "跌幅"]):
            return {"metric": "profit_loss_pct", "op": "<=", "threshold": -abs(number), "raw": text}
        return {"metric": "profit_loss_pct", "op": ">=", "threshold": abs(number), "raw": text}

    down_keywords = ["跌到", "跌至", "跌破", "低于", "低过", "小于", "以下", "下方", "<", "≤", "不高于"]
    up_keywords = ["涨到", "涨至", "突破", "高于", "大于", "以上", "上方", "开卖", "减仓", "卖", ">", "≥", "不低于"]
    if any(token in text for token in down_keywords):
        return {"metric": "current_price", "op": "<=", "threshold": number, "raw": text}
    if any(token in text for token in up_keywords):
        return {"metric": "current_price", "op": ">=", "threshold": number, "raw": text}
    if default_price_op:
        return {"metric": "current_price", "op": default_price_op, "threshold": number, "raw": text}
    return None


def condition_is_triggered(rule, row):
    value = float(row.get(rule["metric"], 0) or 0)
    if rule["op"] == "<=":
        return value <= rule["threshold"], value
    if rule["op"] == ">=":
        return value >= rule["threshold"], value
    return False, value


def format_condition_value(metric, value):
    if metric == "profit_loss_pct":
        return f"{value:.2f}%"
    return f"{value:.3f}"


def thesis_condition_alerts(portfolio_row, thesis_row):
    if thesis_row is None:
        return []
    condition_fields = [
        ("wrong_signal", "逻辑失效信号", None, "红色"),
        ("add_condition", "加仓条件触发", "<=", "蓝色"),
        ("reduce_condition", "减仓条件触发", ">=", "橙色"),
        ("sell_condition", "清仓条件触发", ">=", "红色"),
    ]
    alerts = []
    for field, title, default_price_op, level in condition_fields:
        for line in split_condition_lines(thesis_row.get(field, "")):
            rule = parse_condition_line(line, default_price_op)
            if not rule:
                continue
            triggered, value = condition_is_triggered(rule, portfolio_row)
            if triggered:
                alerts.append([
                    title,
                    f"{portfolio_row['stock_name']} 触发：{line}。当前值 {format_condition_value(rule['metric'], value)}。",
                    level,
                ])
    return alerts


def build_risk_alerts():
    thresholds = get_risk_thresholds()
    df = portfolio_df()
    thesis = read_sql("SELECT * FROM stock_thesis")
    thesis_codes = set(thesis["stock_code"].astype(str)) if not thesis.empty else set()
    thesis_by_code = {
        str(r["stock_code"]): r.to_dict()
        for _, r in thesis.iterrows()
    } if not thesis.empty else {}
    alerts = []

    if df.empty:
        return alerts, df

    max_holdings = thresholds["max_holdings"]
    pos_limit = thresholds["single_position_pct"]
    loss_limit = thresholds["single_loss_pct"]
    industry_limit = thresholds["industry_concentration_pct"]

    if len(df) > max_holdings:
        alerts.append(["持仓数量偏多", f"当前持仓 {len(df)} 只，超过阈值 {max_holdings} 只，管理难度较高。", "黄色"])

    for _, r in df.iterrows():
        if r["position_pct"] > pos_limit:
            alerts.append(["单票仓位集中", f"{r['stock_name']} 仓位 {r['position_pct']:.2f}%，超过 {pos_limit:g}%。", "橙色"])
        if r["profit_loss_pct"] < loss_limit:
            alerts.append(["单票亏损较大", f"{r['stock_name']} 当前亏损 {r['profit_loss_pct']:.2f}%，超过阈值 {loss_limit:g}%，建议复盘原逻辑是否失效。", "橙色"])
        if str(r["stock_code"]) not in thesis_codes:
            alerts.append(["缺少逻辑卡", f"{r['stock_name']} 尚未填写个股逻辑卡。", "黄色"])
        else:
            alerts.extend(thesis_condition_alerts(r, thesis_by_code.get(str(r["stock_code"]))))

    classified = df[df["industry"].astype(str).str.strip().ne("")]
    ind = classified.groupby("industry")["market_value"].sum().reset_index()
    total = df["market_value"].sum()
    for _, r in ind.iterrows():
        if total > 0 and r["market_value"] / total * 100 > industry_limit:
            alerts.append(["行业仓位集中", f"{r['industry']} 行业仓位超过 {industry_limit:g}%。", "橙色"])

    today_review = read_sql("SELECT COUNT(*) AS n FROM daily_reviews WHERE review_date=?", [str(date.today())])["n"].iloc[0]
    if today_review == 0:
        alerts.append(["复盘缺失", "今天还没有填写每日复盘。", "黄色"])

    return alerts, df


def build_portfolio_import_df(raw, mapping):
    alias_map = load_alias_map()
    rows = []
    filtered_count = 0
    for _, r in raw.iterrows():
        stock_name = clean_text(r.get(mapping.get("stock_name", ""), ""))
        stock_code = clean_stock_code(r.get(mapping.get("stock_code", ""), ""))
        shares = clean_number(r.get(mapping.get("shares", ""), 0))
        if is_non_holding_row(stock_name, stock_code, shares):
            filtered_count += 1
            continue
        alias_key = normalize_alias_name(stock_name)
        # 没代码、但名称在别名表里命中真实代码 → 自动补齐
        if not stock_code and stock_name and alias_key in alias_map:
            stock_code = alias_map[alias_key]
        if not stock_code and stock_name:
            stock_code = stock_name
        row = {
            "stock_code": stock_code,
            "stock_name": stock_name,
            "shares": shares,
            "cost_price": clean_number(r.get(mapping.get("cost_price", ""), 0)),
            "current_price": clean_number(r.get(mapping.get("current_price", ""), 0)),
            "industry": clean_text(r.get(mapping.get("industry", ""), "")) if mapping.get("industry") else "",
            "tag": clean_text(r.get(mapping.get("tag", ""), "")) if mapping.get("tag") else "",
            "note": clean_text(r.get(mapping.get("note", ""), "")) if mapping.get("note") else "",
        }
        row["market_value"] = row["shares"] * row["current_price"]
        row["profit_loss"] = row["market_value"] - row["shares"] * row["cost_price"]
        row["profit_loss_pct"] = 0 if row["shares"] * row["cost_price"] == 0 else row["profit_loss"] / (row["shares"] * row["cost_price"]) * 100
        if row["stock_code"] or row["stock_name"]:
            rows.append(row)
    out = pd.DataFrame(rows)
    out.attrs["filtered_count"] = filtered_count
    return out


def validate_portfolio_import(df):
    issues = []
    if df.empty:
        issues.append("没有识别到有效持仓行。")
        return issues
    missing_code = df["stock_code"].eq("").sum()
    missing_name = df["stock_name"].eq("").sum()
    zero_shares = df["shares"].le(0).sum()
    zero_price = df["current_price"].le(0).sum()
    duplicate_codes = df[df["stock_code"].duplicated(keep=False) & df["stock_code"].ne("")]["stock_code"].unique()

    if missing_code:
        issues.append(f"{missing_code} 行缺少股票代码。")
    if missing_name:
        issues.append(f"{missing_name} 行缺少股票名称。")
    if zero_shares:
        issues.append(f"{zero_shares} 行持仓数量为 0 或无法识别。")
    if zero_price:
        issues.append(f"{zero_price} 行当前价为 0 或无法识别。")
    if len(duplicate_codes):
        issues.append("存在重复股票代码：" + "、".join(map(str, duplicate_codes[:10])))
    return issues


# 三种导入模式各自要在 ON CONFLICT 时更新哪些字段
_PORTFOLIO_UPSERT_FIELDS = {
    "仅更新当前价": ["stock_name", "current_price"],
    "仅更新数量和价格": ["stock_name", "shares", "cost_price", "current_price"],
    "完整更新": ["stock_name", "shares", "cost_price", "current_price", "industry", "tag", "note"],
}


def _build_portfolio_upsert_sql(mode: str) -> str:
    fields = _PORTFOLIO_UPSERT_FIELDS.get(mode, _PORTFOLIO_UPSERT_FIELDS["完整更新"])
    set_clause = ",\n            ".join(f"{f}=excluded.{f}" for f in fields)
    return f"""
        INSERT INTO portfolio
        (stock_code, stock_name, shares, cost_price, current_price, industry, tag, note, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(stock_code) DO UPDATE SET
            {set_clause},
            updated_at=excluded.updated_at
    """


def import_portfolio_rows(df, mode, replace_all):
    # 导入前自动备份，方便误导入后回滚
    backup_db("before_import")

    if replace_all:
        exec_sql("DELETE FROM portfolio")

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    count = 0
    conn = get_conn()
    try:
        cur = conn.cursor()
        for _, row in df.iterrows():
            stock_code = clean_stock_code(row.get("stock_code", ""))
            stock_name = clean_text(row.get("stock_name", ""))
            if not stock_code or not stock_name:
                continue
            # 导入时如果出现"真实代码 + 中文名"配对，也顺带写入别名表
            if looks_like_real_code(stock_code) and stock_name and stock_name != stock_code:
                try:
                    upsert_alias(stock_name, stock_code)
                except Exception:
                    pass

            payload = {
                "stock_code": stock_code,
                "stock_name": stock_name,
                "shares": clean_number(row.get("shares", 0)),
                "cost_price": clean_number(row.get("cost_price", 0)),
                "current_price": clean_number(row.get("current_price", 0)),
                "industry": clean_text(row.get("industry", "")),
                "tag": clean_text(row.get("tag", "")),
                "note": clean_text(row.get("note", "")),
            }
            sql = _build_portfolio_upsert_sql(mode)
            cur.execute(
                sql,
                (
                    payload["stock_code"], payload["stock_name"], payload["shares"], payload["cost_price"],
                    payload["current_price"], payload["industry"], payload["tag"], payload["note"], now,
                ),
            )
            count += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return count


def parse_pasted_table(text):
    text = text.strip()
    if not text:
        return pd.DataFrame()
    try:
        return pd.read_csv(StringIO(text), sep=None, engine="python")
    except Exception:
        rows = [line.split() for line in text.splitlines() if line.strip()]
        if not rows:
            return pd.DataFrame()
        return pd.DataFrame(rows[1:], columns=rows[0])


def parse_credit_position_text(text):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    rows = []
    first_line = re.compile(r"^(.+?)\s+([+-]?\d[\d,]*\.?\d*)\s+(\d+)\s+(\d+\.?\d*)$")
    second_line = re.compile(r"^([\d,]+\.?\d*)\s+([+-]?\d+\.?\d*)%?\s+(\d+)\s+(\d+\.?\d*)$")
    alias_map = load_alias_map()

    i = 0
    while i < len(lines) - 1:
        top = first_line.match(lines[i])
        bottom = second_line.match(lines[i + 1])
        if top and bottom:
            stock_name = top.group(1).strip()
            # 优先用别名表的真实代码；没有就退回用名称作为临时代码
            resolved_code = alias_map.get(normalize_alias_name(stock_name), stock_name)
            rows.append(
                {
                    "stock_code": resolved_code,
                    "stock_name": stock_name,
                    "shares": clean_number(top.group(3)),
                    "cost_price": clean_number(top.group(4)),
                    "current_price": clean_number(bottom.group(4)),
                    "industry": "",
                    "tag": "截图导入",
                    "note": f"截图识别：市值 {bottom.group(1)}，盈亏 {top.group(2)}，盈亏率 {bottom.group(2)}%",
                }
            )
            i += 2
        else:
            i += 1
    return pd.DataFrame(rows)


def _strip_code_suffix(code: str) -> str:
    """把 600519.SH / 00700.HK 这样的代码拆成纯数字。返回 (纯数字, 后缀)。"""
    text = str(code).strip().upper()
    m = re.fullmatch(r"(\d{4,6})(?:\.(SH|SZ|BJ|HK|US))?", text)
    if not m:
        return text, ""
    return m.group(1), m.group(2) or ""


def _a_share_quote_symbol(code: str) -> str:
    bare, suffix = _strip_code_suffix(code)
    suffix = suffix.upper()
    if suffix == "SH":
        return f"sh{bare}"
    if suffix == "SZ":
        return f"sz{bare}"
    if suffix == "BJ":
        return f"bj{bare}"
    if bare.startswith(("5", "6", "9")):
        return f"sh{bare}"
    if bare.startswith(("0", "1", "2", "3")):
        return f"sz{bare}"
    if bare.startswith(("4", "8")):
        return f"bj{bare}"
    return f"sh{bare}"


def fetch_a_share_prices_tx(items):
    """用腾讯 quote 接口按代码批量取 A 股现价。items 为 [(原始代码, 纯数字代码)]。"""
    if not items:
        return {}
    try:
        import requests
    except ImportError:
        return {}
    symbol_to_original = {
        _a_share_quote_symbol(original): original
        for original, _ in items
    }
    out = {}
    symbols = list(symbol_to_original.keys())
    for i in range(0, len(symbols), 80):
        chunk = symbols[i:i + 80]
        try:
            with without_proxy_env():
                resp = requests.get(
                    "https://qt.gtimg.cn/q=" + ",".join(chunk),
                    timeout=12,
                )
            resp.encoding = resp.apparent_encoding or "gbk"
        except Exception:
            continue
        text = resp.content.decode("gbk", errors="ignore")
        for part in text.split(";"):
            if "=\"" not in part:
                continue
            left, raw = part.split("=\"", 1)
            symbol = left.replace("v_", "").strip()
            values = raw.strip().strip('"').split("~")
            if len(values) < 4:
                continue
            price = pd.to_numeric(values[3], errors="coerce")
            if pd.isna(price) or price <= 0:
                continue
            original = symbol_to_original.get(symbol)
            if not original:
                continue
            out[original] = {
                "current_price": float(price),
                "name": values[1] if len(values) > 1 else "",
                "source": "腾讯实时行情",
            }
    if out:
        fetch_latest_prices._last_error = None
    return out


def fetch_latest_prices(codes):
    """从 AKShare 拉取 A 股 / 港股实时现价。
    输入：代码列表（可包含临时代码、纯数字、带后缀代码）。
    输出：{原始代码: {"current_price": float, "name": str, "source": str}}
    抓不到的代码不出现在返回里。AKShare 不可用时返回空字典并把异常放在 _last_error。
    """
    fetch_latest_prices._last_error = None
    cleaned = [str(c).strip() for c in codes if c and str(c).strip()]
    if not cleaned:
        return {}

    # 把每个原始代码拆成纯数字 + 是否港股
    parsed = []
    a_bare = set()
    hk_bare = set()
    for original in cleaned:
        bare, suffix = _strip_code_suffix(original)
        if not bare.isdigit():
            continue  # 临时代码（中文名）跳过
        is_hk = suffix == "HK" or len(bare) == 5
        parsed.append((original, bare, is_hk))
        (hk_bare if is_hk else a_bare).add(bare)

    if not parsed:
        return {}

    try:
        import akshare as ak
    except ImportError as exc:
        fetch_latest_prices._last_error = f"未安装 akshare：{exc}"
        return {}

    out = {}

    # A 股一次抓全市场快照（约 5000 行，1-2 秒）
    if a_bare:
        try:
            with without_proxy_env():
                df = ak.stock_zh_a_spot_em()
            df["代码"] = df["代码"].astype(str)
            hit = df[df["代码"].isin(a_bare)].set_index("代码")
            for original, bare, is_hk in parsed:
                if is_hk or bare not in hit.index:
                    continue
                row = hit.loc[bare]
                price = pd.to_numeric(row.get("最新价"), errors="coerce")
                if pd.isna(price) or price <= 0:
                    continue
                out[original] = {
                    "current_price": float(price),
                    "name": str(row.get("名称", "")),
                    "source": "AKShare·A股",
                }
        except Exception as exc:
            fetch_latest_prices._last_error = f"A 股行情抓取失败：{exc}"

        missing_a = [
            (original, bare)
            for original, bare, is_hk in parsed
            if not is_hk and original not in out
        ]
        tx_quotes = fetch_a_share_prices_tx(missing_a)
        out.update(tx_quotes)
        missing_a = [
            (original, bare)
            for original, bare in missing_a
            if original not in out
        ]
        if missing_a:
            hist_errors = []
            for original, bare in missing_a:
                try:
                    with without_proxy_env():
                        hist = ak.stock_zh_a_hist(symbol=bare, period="daily", adjust="")
                    if hist is None or hist.empty:
                        continue
                    last = hist.tail(1).iloc[0]
                    price = pd.to_numeric(last.get("收盘"), errors="coerce")
                    if pd.isna(price) or price <= 0:
                        continue
                    out[original] = {
                        "current_price": float(price),
                        "name": "",
                        "source": f"AKShare·A股日线收盘({last.get('日期', '')})",
                    }
                except Exception as hist_exc:
                    hist_errors.append(f"{bare}: {hist_exc}")
            if hist_errors and not out:
                prev = fetch_latest_prices._last_error or ""
                fetch_latest_prices._last_error = (prev + "；A 股日线兜底失败：" + "；".join(hist_errors[:3])).strip("；")

    # 港股
    if hk_bare:
        try:
            with without_proxy_env():
                df = ak.stock_hk_spot_em()
            df["代码"] = df["代码"].astype(str)
            hit = df[df["代码"].isin(hk_bare)].set_index("代码")
            for original, bare, is_hk in parsed:
                if not is_hk or bare not in hit.index:
                    continue
                row = hit.loc[bare]
                price = pd.to_numeric(row.get("最新价"), errors="coerce")
                if pd.isna(price) or price <= 0:
                    continue
                out[original] = {
                    "current_price": float(price),
                    "name": str(row.get("名称", "")),
                    "source": "AKShare·港股",
                }
        except Exception as exc:
            prev = fetch_latest_prices._last_error or ""
            fetch_latest_prices._last_error = (prev + f" 港股行情抓取失败：{exc}").strip()

    return out


fetch_latest_prices._last_error = None


def fetch_market_name_code_map(include_hk: bool = True):
    """从 AKShare 拉全市场快照，返回 [{"name": str, "code": str, "market": "A"/"HK"}]。
    抓不到时返回空 list，错误信息挂在 _last_error。
    """
    fetch_market_name_code_map._last_error = None
    try:
        import akshare as ak
    except ImportError as exc:
        fetch_market_name_code_map._last_error = f"未安装 akshare：{exc}"
        return []

    rows = []
    try:
        with without_proxy_env():
            df = ak.stock_info_a_code_name()
        for _, r in df.iterrows():
            code = str(r.get("code", "") or r.get("代码", "")).strip()
            name = str(r.get("name", "") or r.get("名称", "")).strip()
            if code and name and code != name:
                rows.append({"name": name, "code": code, "market": "A"})
    except Exception as exc:
        try:
            with without_proxy_env():
                df = ak.stock_zh_a_spot_em()
            for _, r in df.iterrows():
                code = str(r.get("代码", "")).strip()
                name = str(r.get("名称", "")).strip()
                if code and name and code != name:
                    rows.append({"name": name, "code": code, "market": "A"})
        except Exception as fallback_exc:
            fetch_market_name_code_map._last_error = f"A 股名单抓取失败：{exc}；实时快照兜底也失败：{fallback_exc}"

    if include_hk:
        try:
            with without_proxy_env():
                df = ak.stock_hk_spot_em()
            for _, r in df.iterrows():
                code = str(r.get("代码", "")).strip()
                name = str(r.get("名称", "")).strip()
                if code and name and code != name:
                    rows.append({"name": name, "code": f"{code}.HK", "market": "HK"})
        except Exception as exc:
            prev = fetch_market_name_code_map._last_error or ""
            fetch_market_name_code_map._last_error = (prev + f" 港股名单抓取失败：{exc}").strip()
    try:
        with without_proxy_env():
            df = ak.fund_etf_spot_em()
        for _, r in df.iterrows():
            code = str(r.get("代码", "")).strip()
            name = str(r.get("名称", "")).strip()
            if code and name and code != name:
                rows.append({"name": name, "code": code, "market": "ETF"})
    except Exception as exc:
        prev = fetch_market_name_code_map._last_error or ""
        fetch_market_name_code_map._last_error = (prev + f" ETF 场内基金名单抓取失败：{exc}").strip()

    try:
        with without_proxy_env():
            df = ak.fund_exchange_rank_em()
        for _, r in df.iterrows():
            code = str(r.get("基金代码", "")).strip()
            name = str(r.get("基金简称", "")).strip()
            if code and name and code != name:
                rows.append({"name": name, "code": code, "market": "ETF"})
    except Exception as exc:
        prev = fetch_market_name_code_map._last_error or ""
        fetch_market_name_code_map._last_error = (prev + f" ETF 排行名单抓取失败：{exc}").strip()

    try:
        with without_proxy_env():
            df = ak.bond_zh_cov()
        for _, r in df.iterrows():
            code = str(r.get("债券代码", "")).strip()
            name = str(r.get("债券简称", "")).strip()
            if code and name and code != name:
                rows.append({"name": name, "code": code, "market": "可转债"})
                if name.endswith("转债"):
                    rows.append({"name": name[:-2] + "发债", "code": code, "market": "可转债"})
                    rows.append({"name": name[:-2] + "配债", "code": code, "market": "可转债"})
    except Exception as exc:
        prev = fetch_market_name_code_map._last_error or ""
        fetch_market_name_code_map._last_error = (prev + f" 可转债名单抓取失败：{exc}").strip()
    return rows


fetch_market_name_code_map._last_error = None


def bulk_import_aliases(only_names=None, include_hk: bool = True, overwrite: bool = False):
    """从 AKShare 批量灌入 stock_alias。
    only_names=None 时把全市场都写进来；给了 set 则只写名称在集合内的。
    overwrite=False 时跳过已存在的名称（避免覆盖用户手填）。
    返回 {"fetched": 抓到行数, "written": 实际写入条数, "skipped": 跳过条数}。
    """
    rows = fetch_market_name_code_map(include_hk=include_hk)
    if not rows:
        return {"fetched": 0, "written": 0, "skipped": 0}

    if only_names is not None:
        only_names = {normalize_alias_name(n) for n in only_names if n}
        rows = [r for r in rows if normalize_alias_name(r["name"]) in only_names]

    existing = set()
    if not overwrite:
        try:
            df = read_sql("SELECT stock_name FROM stock_alias")
            if not df.empty:
                existing = set(df["stock_name"].astype(str).map(normalize_alias_name))
        except Exception:
            pass

    if rows:
        backup_db("before_bulk_alias")

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    written = 0
    skipped = 0
    conn = get_conn()
    try:
        cur = conn.cursor()
        seen_names = set()
        for r in rows:
            name = r["name"]
            # 同一批 rows 里同名（A/HK 同名情况）只取第一条避免重复 upsert
            normalized_name = normalize_alias_name(name)
            if normalized_name in seen_names:
                skipped += 1
                continue
            seen_names.add(normalized_name)
            if not overwrite and normalized_name in existing:
                skipped += 1
                continue
            cur.execute(
                """
                INSERT INTO stock_alias (stock_name, stock_code, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(stock_name) DO UPDATE SET
                    stock_code=excluded.stock_code,
                    updated_at=excluded.updated_at
                """,
                [name, r["code"], now],
            )
            written += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {"fetched": len(rows), "written": written, "skipped": skipped}


def preview_code_migration(old_code, new_code):
    old_code = clean_stock_code(old_code)
    new_code = clean_stock_code(new_code)
    if not old_code or not new_code or old_code == new_code:
        return {
            "old_code": old_code,
            "new_code": new_code,
            "valid": False,
            "reason": "旧代码和新代码不能为空，且不能相同。",
        }

    tables = {
        "portfolio": "portfolio",
        "stock_thesis": "stock_thesis",
        "trades": "trades",
        "portfolio_snapshots": "portfolio_snapshots",
    }
    counts = {}
    target_counts = {}
    for key, table in tables.items():
        counts[key] = int(read_sql(f"SELECT COUNT(*) AS n FROM {table} WHERE stock_code=?", [old_code])["n"].iloc[0])
        target_counts[key] = int(read_sql(f"SELECT COUNT(*) AS n FROM {table} WHERE stock_code=?", [new_code])["n"].iloc[0])

    stock_name = ""
    for table in ("portfolio", "stock_thesis", "trades", "portfolio_snapshots"):
        name_df = read_sql(f"SELECT stock_name FROM {table} WHERE stock_code=? AND stock_name<>'' LIMIT 1", [old_code])
        if not name_df.empty:
            stock_name = clean_text(name_df["stock_name"].iloc[0])
            break

    return {
        "old_code": old_code,
        "new_code": new_code,
        "stock_name": stock_name,
        "valid": any(counts.values()),
        "counts": counts,
        "target_counts": target_counts,
        "target_exists": target_counts["portfolio"] > 0 or target_counts["stock_thesis"] > 0,
    }


def migrate_stock_code(old_code, new_code, merge_mode="skip", skip_backup=False, preview=None):
    """跨表迁移股票代码。merge_mode=skip 时，目标主表已存在则跳过。"""
    preview = preview or preview_code_migration(old_code, new_code)
    if not preview["valid"]:
        return {"skipped": True, "reason": preview.get("reason", "旧代码不存在。"), "preview": preview}

    old_code = preview["old_code"]
    new_code = preview["new_code"]
    merge_mode = merge_mode if merge_mode in ("skip", "merge") else "skip"
    if merge_mode == "skip" and preview["target_exists"]:
        result = {"skipped": True, "reason": "目标代码已存在。", "preview": preview}
        _write_code_migration_log(preview, merge_mode, result)
        return result

    if not skip_backup:
        backup_db("before_code_migration")
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    result = {"skipped": False, "updated": {}, "deleted": {}}
    conn = get_conn()
    try:
        cur = conn.cursor()
        if merge_mode == "merge" and preview["target_counts"]["portfolio"] > 0 and preview["counts"]["portfolio"] > 0:
            old_row = cur.execute(
                "SELECT shares, cost_price, current_price, industry, tag, note FROM portfolio WHERE stock_code=?",
                [old_code],
            ).fetchone()
            new_row = cur.execute(
                "SELECT shares, cost_price, current_price, industry, tag, note FROM portfolio WHERE stock_code=?",
                [new_code],
            ).fetchone()
            if old_row and new_row:
                old_shares, old_cost, old_price, old_industry, old_tag, old_note = old_row
                new_shares, new_cost, new_price, new_industry, new_tag, new_note = new_row
                total_shares = float(old_shares or 0) + float(new_shares or 0)
                total_cost_value = float(old_shares or 0) * float(old_cost or 0) + float(new_shares or 0) * float(new_cost or 0)
                merged_cost = total_cost_value / total_shares if total_shares else float(new_cost or old_cost or 0)
                merged_price = float(new_price or old_price or 0)
                merged_note = "；".join([x for x in [clean_text(new_note), clean_text(old_note)] if x])
                cur.execute(
                    """
                    UPDATE portfolio
                    SET shares=?, cost_price=?, current_price=?, industry=?, tag=?, note=?, updated_at=?
                    WHERE stock_code=?
                    """,
                    [
                        total_shares,
                        merged_cost,
                        merged_price,
                        clean_text(new_industry or old_industry),
                        clean_text(new_tag or old_tag),
                        merged_note,
                        now,
                        new_code,
                    ],
                )
                cur.execute("DELETE FROM portfolio WHERE stock_code=?", [old_code])
                result["updated"]["portfolio"] = 1
                result["deleted"]["portfolio"] = 1
        else:
            cur.execute("UPDATE portfolio SET stock_code=?, updated_at=? WHERE stock_code=?", [new_code, now, old_code])
            result["updated"]["portfolio"] = cur.rowcount

        if merge_mode == "merge" and preview["target_counts"]["stock_thesis"] > 0 and preview["counts"]["stock_thesis"] > 0:
            cur.execute("DELETE FROM stock_thesis WHERE stock_code=?", [old_code])
            result["deleted"]["stock_thesis"] = cur.rowcount
        else:
            cur.execute("UPDATE stock_thesis SET stock_code=?, updated_at=? WHERE stock_code=?", [new_code, now, old_code])
            result["updated"]["stock_thesis"] = cur.rowcount

        cur.execute("UPDATE trades SET stock_code=? WHERE stock_code=?", [new_code, old_code])
        result["updated"]["trades"] = cur.rowcount
        cur.execute("UPDATE portfolio_snapshots SET stock_code=? WHERE stock_code=?", [new_code, old_code])
        result["updated"]["portfolio_snapshots"] = cur.rowcount
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    _write_code_migration_log(preview, merge_mode, result)
    return result


def _write_code_migration_log(preview, merge_mode, result):
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    exec_sql(
        """
        INSERT INTO code_migration_log
        (old_code, new_code, stock_name, merge_mode, preview_json, result_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        [
            preview.get("old_code", ""),
            preview.get("new_code", ""),
            preview.get("stock_name", ""),
            merge_mode,
            json.dumps(preview, ensure_ascii=False),
            json.dumps(result, ensure_ascii=False),
            now,
        ],
    )


def apply_aliases_to_portfolio():
    """把当前持仓里『代码=名称』的临时记录，根据 stock_alias 批量改成真实代码。
    返回 {"replaced": 改名条数, "skipped_existing": 因新代码已存在而跳过的条数}。
    会在动作前自动备份。
    """
    df = portfolio_df()
    if df.empty:
        return {"replaced": 0, "skipped_existing": 0}
    alias_map = load_alias_map()
    if not alias_map:
        return {"replaced": 0, "skipped_existing": 0}

    # 找出"代码 == 名称"且有真实映射的临时记录
    temp_rows = df[df["stock_code"].astype(str).map(normalize_alias_name) == df["stock_name"].astype(str).map(normalize_alias_name)]
    fixable = temp_rows[temp_rows["stock_name"].astype(str).map(normalize_alias_name).isin(alias_map.keys())]
    if fixable.empty:
        return {"replaced": 0, "skipped_existing": 0}

    backup_db("before_alias_apply")
    replaced = 0
    skipped_existing = 0
    for _, r in fixable.iterrows():
        old_code = str(r["stock_code"])
        new_code = alias_map.get(normalize_alias_name(r["stock_name"]))
        if not new_code or new_code == old_code:
            continue
        preview = preview_code_migration(old_code, new_code)
        result = migrate_stock_code(
            old_code,
            new_code,
            merge_mode="skip",
            skip_backup=True,
            preview=preview,
        )
        if result.get("skipped"):
            skipped_existing += 1
        else:
            replaced += 1
    return {"replaced": replaced, "skipped_existing": skipped_existing}


def apply_price_updates(updates):
    """把 {code: new_price} 批量写入 portfolio。导入前自动备份。返回写入条数。"""
    if not updates:
        return 0
    backup_db("before_price_update")
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_conn()
    try:
        cur = conn.cursor()
        n = 0
        for code, new_price in updates.items():
            cur.execute(
                "UPDATE portfolio SET current_price=?, updated_at=? WHERE stock_code=?",
                [float(new_price), now, str(code)],
            )
            n += cur.rowcount
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return n


def render_portfolio_import_workflow(raw, source_name, key_prefix):
    if raw.empty:
        st.info("没有可预览的数据。")
        return

    raw = raw.dropna(how="all")
    st.write(f"{source_name}原始数据预览")
    st.dataframe(raw.head(30), use_container_width=True, hide_index=True)

    guessed = guess_portfolio_mapping(raw.columns)
    mapping = {
        "stock_code": guessed.get("stock_code", ""),
        "stock_name": guessed.get("stock_name", ""),
        "shares": guessed.get("shares", ""),
        "cost_price": guessed.get("cost_price", ""),
        "current_price": guessed.get("current_price", ""),
        "industry": "",
        "tag": "",
        "note": "",
    }
    mode = "完整更新"

    with st.expander("高级设置：修改识别字段", expanded=False):
        st.caption("一般不用调整。只有系统识别错列时再展开修改。")
        cols = [""] + list(raw.columns)
        m1, m2, m3 = st.columns(3)

        def select_mapping(label, field, container):
            default = mapping.get(field, "")
            index = cols.index(default) if default in cols else 0
            return container.selectbox(label, cols, index=index, key=f"{key_prefix}_{field}")

        with m1:
            mapping["stock_code"] = select_mapping("股票代码列", "stock_code", st)
            mapping["stock_name"] = select_mapping("股票名称列", "stock_name", st)
            mapping["shares"] = select_mapping("持仓数量列", "shares", st)
        with m2:
            mapping["cost_price"] = select_mapping("成本价列", "cost_price", st)
            mapping["current_price"] = select_mapping("当前价列", "current_price", st)
            mapping["industry"] = select_mapping("行业列，可空", "industry", st)
        with m3:
            mapping["tag"] = select_mapping("标签列，可空", "tag", st)
            mapping["note"] = select_mapping("备注列，可空", "note", st)
            mode = st.radio(
                "写入方式",
                ["完整更新", "仅更新数量和价格", "仅更新当前价"],
                key=f"{key_prefix}_mode",
            )

    required = [mapping["stock_name"], mapping["shares"], mapping["cost_price"], mapping["current_price"]]
    replace_all = st.checkbox("导入前清空当前持仓", value=False, key=f"{key_prefix}_replace")
    snapshot_after_import = st.checkbox("导入成功后自动保存今日快照", value=True, key=f"{key_prefix}_snapshot")

    if any(not x for x in required):
        st.warning("股票名称、持仓数量、成本价、当前价为必选字段。没有股票代码时，会用股票名称作为临时代码。")
        return
    if not mapping["stock_code"]:
        st.info("未选择股票代码列，本次会用股票名称作为临时代码。后续接行情前建议补全真实股票代码。")

    import_df = build_portfolio_import_df(raw, mapping)
    issues = validate_portfolio_import(import_df)
    filtered_count = import_df.attrs.get("filtered_count", 0)

    st.write("即将导入的持仓")
    if filtered_count:
        st.info(f"已自动过滤 {filtered_count} 行汇总/无效行。")
    if import_df.empty:
        st.info("暂无可导入持仓。")
    else:
        st.dataframe(display_df(import_df, portfolio_display_columns()), use_container_width=True, hide_index=True)
    if issues:
        for issue in issues:
            st.warning(issue)

    confirm = st.checkbox("我已检查预览结果，确认写入持仓", key=f"{key_prefix}_confirm")
    if st.button("确认导入持仓", key=f"{key_prefix}_submit", disabled=not confirm):
        count = import_portfolio_rows(import_df, mode, replace_all)
        snap_count = save_snapshot(date.today()) if snapshot_after_import else 0
        message = f"已导入 {count} 条持仓。"
        if snapshot_after_import:
            message += f" 已保存 {snap_count} 条今日快照。"
        st.success(message)
        st.rerun()


def save_snapshot(snapshot_date):
    df = portfolio_df()
    if df.empty:
        return 0
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM portfolio_snapshots WHERE snapshot_date=?", (str(snapshot_date),))
        for _, r in df.iterrows():
            cur.execute(
                """
                INSERT INTO portfolio_snapshots
                (snapshot_date, stock_code, stock_name, shares, cost_price, current_price,
                 market_value, profit_loss, profit_loss_pct, position_pct)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(snapshot_date), r["stock_code"], r["stock_name"], r["shares"],
                    r["cost_price"], r["current_price"], r["market_value"],
                    r["profit_loss"], r["profit_loss_pct"], r["position_pct"]
                ),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return len(df)


def excel_bytes(sheets: dict):
    output = BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        for name, df in sheets.items():
            df.to_excel(writer, index=False, sheet_name=name[:31])
    output.seek(0)
    return output.getvalue()


def format_money(x):
    try:
        return f"{x:,.2f}"
    except Exception:
        return "0.00"


def display_df(df, columns=None):
    if df is None or df.empty:
        return df
    shown = df.copy()
    if columns:
        available = [col for col in columns if col in shown.columns]
        shown = shown[available]
    return shown.rename(columns=COLUMN_LABELS)


def portfolio_display_columns():
    return [
        "stock_code",
        "stock_name",
        "market_value",
        "profit_loss",
        "shares",
        "cost_price",
        "current_price",
        "profit_loss_pct",
    ]


def dashboard_page():
    st.header("首页总览")
    df = portfolio_df()
    trades_today = read_sql("SELECT COUNT(*) AS n FROM trades WHERE trade_date=?", [str(date.today())])["n"].iloc[0]
    review_today = read_sql("SELECT COUNT(*) AS n FROM daily_reviews WHERE review_date=?", [str(date.today())])["n"].iloc[0]

    total_mv = 0 if df.empty else df["market_value"].sum()
    total_pl = 0 if df.empty else df["profit_loss"].sum()
    max_position = 0 if df.empty else df["position_pct"].max()

    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("持仓市值", format_money(total_mv))
    c2.metric("持仓盈亏", format_money(total_pl))
    c3.metric("持仓股票数", 0 if df.empty else len(df))
    c4.metric("最大单票仓位", f"{max_position:.2f}%")
    c5.metric("今日交易数", int(trades_today))

    if review_today == 0:
        st.warning("今天还没有写每日复盘。")
    else:
        st.success("今天已完成每日复盘。")

    if df.empty:
        st.info("当前没有持仓。请先到【持仓管理】导入或手动新增。")
        return

    st.subheader("当前持仓")
    sorted_df = df.sort_values("market_value", ascending=False)
    st.dataframe(display_df(sorted_df, portfolio_display_columns()), use_container_width=True, hide_index=True)

    left, right = st.columns(2)
    with left:
        chart_df = (sorted_df.head(10) if len(sorted_df) > 10 else sorted_df).copy()
        chart_df["持仓市值_万元"] = chart_df["market_value"] / 10000
        chart_df["市值标签"] = chart_df["持仓市值_万元"].map(lambda x: f"{x:,.1f}万")
        title = "前十大持仓市值" if len(sorted_df) > 10 else "持仓市值分布"
        fig = px.bar(
            chart_df.sort_values("持仓市值_万元"),
            x="持仓市值_万元",
            y="stock_name",
            orientation="h",
            text="市值标签",
            title=title,
            labels={"持仓市值_万元": "持仓市值（万元）", "stock_name": "股票名称"},
        )
        fig.update_traces(textposition="outside", cliponaxis=False)
        fig.update_layout(
            yaxis_title="",
            xaxis_title="持仓市值（万元）",
            margin=dict(l=10, r=80, t=60, b=30),
            showlegend=False,
        )
        st.plotly_chart(fig, use_container_width=True)
    with right:
        profit_df = sorted_df.copy()
        profit_df["持仓盈亏_万元"] = profit_df["profit_loss"] / 10000
        profit_df["亏损金额_万元"] = profit_df["profit_loss"].abs() / 10000
        profit_df["盈亏标签"] = profit_df["持仓盈亏_万元"].map(lambda x: f"{x:+,.1f}万")
        gain_df = profit_df[profit_df["profit_loss"] > 0].sort_values("持仓盈亏_万元", ascending=False).head(10)
        loss_df = profit_df[profit_df["profit_loss"] < 0].sort_values("亏损金额_万元", ascending=False).head(10)

        st.markdown("##### 盈利排行")
        if gain_df.empty:
            st.info("暂无盈利持仓。")
        else:
            gain_fig = px.bar(
                gain_df.sort_values("持仓盈亏_万元"),
                x="持仓盈亏_万元",
                y="stock_name",
                orientation="h",
                text="盈亏标签",
                labels={"持仓盈亏_万元": "盈利金额（万元）", "stock_name": "股票名称"},
            )
            gain_fig.update_traces(marker_color="#d62728", textposition="outside", cliponaxis=False)
            gain_fig.update_layout(
                yaxis_title="",
                xaxis_title="盈利金额（万元）",
                margin=dict(l=10, r=80, t=20, b=30),
                height=260,
                showlegend=False,
            )
            st.plotly_chart(gain_fig, use_container_width=True)

        st.markdown("##### 亏损排行")
        if loss_df.empty:
            st.info("暂无亏损持仓。")
        else:
            loss_fig = px.bar(
                loss_df.sort_values("亏损金额_万元"),
                x="亏损金额_万元",
                y="stock_name",
                orientation="h",
                text="盈亏标签",
                labels={"亏损金额_万元": "亏损金额（万元）", "stock_name": "股票名称"},
            )
            loss_fig.update_traces(marker_color="#2ca02c", textposition="outside", cliponaxis=False)
            loss_fig.update_layout(
                yaxis_title="",
                xaxis_title="亏损金额（万元）",
                margin=dict(l=10, r=80, t=20, b=30),
                height=320,
                showlegend=False,
            )
            st.plotly_chart(loss_fig, use_container_width=True)


def portfolio_page():
    st.header("持仓管理")
    st.caption("优先把券商导出的 Excel/CSV、复制出来的表格或截图识别结果转成标准持仓。所有自动识别都需要人工确认后才会写入。")

    tab1, tab2, tab3, tab4, tab5, tab6 = st.tabs([
        "导入中心", "粘贴表格", "手动新增/更新", "删除/快照", "名称→代码映射", "一键更新现价",
    ])

    with tab1:
        st.subheader("Excel / CSV 导入")
        uploaded = st.file_uploader("上传券商导出的 Excel 或 CSV", type=["xlsx", "xls", "csv"])
        if uploaded:
            if uploaded.name.lower().endswith("csv"):
                raw = pd.read_csv(uploaded)
            else:
                raw = pd.read_excel(uploaded)
            render_portfolio_import_workflow(raw, "文件", "file_import")

        st.divider()
        st.subheader("截图 OCR")
        st.caption("当前入口保持人工确认：先上传截图预览；如果本机已安装 pytesseract 和 Tesseract，可尝试自动识别；否则把 OCR 或手工整理出的表格文本粘贴到【粘贴表格】页。")
        image = st.file_uploader("上传券商 APP 持仓截图", type=["png", "jpg", "jpeg"], key="portfolio_ocr_image")
        if image:
            st.image(image, caption="持仓截图预览", width=360)
            if st.button("尝试 OCR 识别截图", key="try_ocr"):
                try:
                    from PIL import Image
                    import pytesseract

                    text = pytesseract.image_to_string(Image.open(image), lang="chi_sim+eng")
                    st.session_state["ocr_text"] = text
                    st.success("OCR 已完成。请检查文本，必要时复制到【粘贴表格】页整理后导入。")
                except Exception as exc:
                    st.error(f"OCR 暂不可用：{exc}")
                    st.info("可以先用微信/QQ/系统截图工具自带 OCR，把识别出的表格文本粘贴到【粘贴表格】页导入。")
        if st.session_state.get("ocr_text"):
            st.text_area("OCR 识别文本", value=st.session_state["ocr_text"], height=220, disabled=True)

    with tab2:
        st.subheader("粘贴券商持仓表")
        st.caption("可从券商软件、Excel、网页表格复制后直接粘贴。普通表格第一行需要是表头；信用交易截图 OCR 文本可选择专用解析。")
        paste_mode = st.radio(
            "粘贴内容格式",
            ["普通表格", "信用交易截图 OCR 文本"],
            horizontal=True,
        )
        pasted = st.text_area(
            "粘贴表格文本",
            height=220,
            placeholder="普通表格：股票代码\t股票名称\t持仓数量\t成本价\t当前价\n截图文本：中微公司 +1,405,524.65 7300 320.328\n2,360,674.00 +0.95% 7300 323.380",
        )
        if pasted.strip():
            if paste_mode == "信用交易截图 OCR 文本":
                raw = parse_credit_position_text(pasted)
                render_portfolio_import_workflow(raw, "截图文本", "screenshot_text_import")
            else:
                raw = parse_pasted_table(pasted)
                render_portfolio_import_workflow(raw, "粘贴", "paste_import")

    with tab3:
        with st.form("portfolio_form"):
            c1, c2, c3 = st.columns(3)
            stock_code = c1.text_input("股票代码")
            stock_name = c2.text_input("股票名称")
            shares = c3.number_input("持仓数量", min_value=0.0, step=100.0)
            c4, c5, c6 = st.columns(3)
            cost_price = c4.number_input("成本价", min_value=0.0, step=0.01, format="%.3f")
            current_price = c5.number_input("当前价", min_value=0.0, step=0.01, format="%.3f")
            industry = c6.text_input("行业")
            tag = st.text_input("标签，例如：趋势突破/周期修复/低估值")
            note = st.text_area("备注")
            submitted = st.form_submit_button("保存持仓")
        if submitted:
            if not stock_code or not stock_name:
                st.error("股票代码和股票名称不能为空。")
            else:
                upsert_portfolio({
                    "stock_code": stock_code,
                    "stock_name": stock_name,
                    "shares": shares,
                    "cost_price": cost_price,
                    "current_price": current_price,
                    "industry": industry,
                    "tag": tag,
                    "note": note,
                })
                st.success("已保存。")
                st.rerun()

    with tab4:
        df = portfolio_df()
        if df.empty:
            st.info("当前没有持仓。")
        else:
            st.dataframe(display_df(df, portfolio_display_columns()), use_container_width=True, hide_index=True)
        c1, c2 = st.columns(2)
        with c1:
            del_code = st.text_input("输入股票代码删除持仓")
            confirm_del_portfolio = st.checkbox("确认删除该持仓", key="confirm_del_portfolio", disabled=not del_code.strip())
            if st.button("删除该持仓", disabled=not confirm_del_portfolio):
                exec_sql("DELETE FROM portfolio WHERE stock_code=?", [del_code.strip()])
                st.success("已删除。")
                st.rerun()
        with c2:
            snap_date = st.date_input("快照日期", value=date.today())
            if st.button("保存今日持仓快照"):
                n = save_snapshot(snap_date)
                st.success(f"已保存 {n} 条持仓快照。")

    with tab5:
        st.subheader("基础股票库 / 名称 → 真实代码映射")
        st.caption(
            "信用交易截图、券商网页表只有中文名时，会先用名称作为临时代码。"
            "在这里先用 AKShare 初始化一份本地基础股票库，后续导入会自动按名称补齐真实代码。"
            "手动新增/更新持仓时若同时填了名称和真实代码，也会自动学进这里。"
        )

        st.markdown("##### 初始化 / 刷新基础股票库（推荐）")
        st.caption(
            "调用 AKShare 拉 A 股基础代码表，并补充 ETF / LOF 等场内基金。"
            "同时补充可转债常见简称，例如“某某转债 / 某某发债 / 某某配债”。"
            "默认不覆盖你已经手填的映射。推荐勾选『同时把持仓里的临时代码改成真实代码』。"
        )
        port_for_alias = portfolio_df()
        names_in_portfolio = sorted(set(port_for_alias["stock_name"].astype(str))) if not port_for_alias.empty else []

        co1, co2 = st.columns([3, 3])
        overwrite_alias = co1.checkbox("覆盖已有映射（默认不覆盖）", key="alias_bulk_overwrite", value=False)
        auto_apply = co2.checkbox(
            "同时把持仓里的临时代码改成真实代码（推荐）",
            key="alias_bulk_auto_apply",
            value=True,
        )

        bb1, bb2, _ = st.columns([1.4, 1.4, 1])
        if bb1.button(
            f"补全当前持仓涉及的名称（{len(names_in_portfolio)} 只）",
            key="alias_bulk_portfolio",
            disabled=not names_in_portfolio,
        ):
            with st.spinner("正在抓取全市场名单..."):
                stat = bulk_import_aliases(only_names=names_in_portfolio, overwrite=overwrite_alias)
            err = getattr(fetch_market_name_code_map, "_last_error", None)
            if err:
                st.error(err)
            msg = f"匹配到 {stat['fetched']} 条；写入 {stat['written']} 条，跳过 {stat['skipped']} 条已有映射。"
            if auto_apply:
                applied = apply_aliases_to_portfolio()
                msg += f" 已把持仓里 {applied['replaced']} 条临时代码改成真实代码"
                if applied["skipped_existing"]:
                    msg += f"（{applied['skipped_existing']} 条因目标代码已存在跳过）"
                msg += "。"
            if stat["fetched"] == 0 and not err:
                st.warning(msg + "（一条都没匹配上：请检查持仓里的中文名和券商页面是否完全一致，或者股票名近期有改名/未上市）")
            else:
                st.success(msg)
            st.rerun()

        if bb2.button("初始化/刷新基础股票库", key="alias_bulk_all"):
            with st.spinner("正在抓取全市场名单..."):
                stat = bulk_import_aliases(only_names=None, overwrite=overwrite_alias)
            err = getattr(fetch_market_name_code_map, "_last_error", None)
            if err:
                st.error(err)
            msg = f"基础股票库抓到 {stat['fetched']} 条（股票 + ETF/场内基金 + 可转债）；写入 {stat['written']} 条，跳过 {stat['skipped']} 条已有映射。"
            if auto_apply:
                applied = apply_aliases_to_portfolio()
                msg += f" 已把持仓里 {applied['replaced']} 条临时代码改成真实代码"
                if applied["skipped_existing"]:
                    msg += f"（{applied['skipped_existing']} 条因目标代码已存在跳过）"
                msg += "。"
            st.success(msg)
            st.rerun()

        st.divider()
        st.markdown("##### 手动新增 / 编辑单条")

        alias_last_message = st.session_state.pop("alias_last_message", None)
        if alias_last_message:
            level, text = alias_last_message
            if level == "success":
                st.success(text)
            elif level == "warning":
                st.warning(text)
            else:
                st.error(text)

        with st.form("alias_form"):
            ac1, ac2 = st.columns(2)
            new_name = ac1.text_input("股票名称")
            new_code = ac2.text_input("真实代码（如 600519、000001.SZ）")
            apply_after_save = st.checkbox("保存后立即回填当前持仓里的临时代码", value=True)
            force_alias_save = st.checkbox("代码不是标准格式也保存", value=False)
            alias_submit = st.form_submit_button("保存映射")
        if alias_submit:
            if not new_name.strip() or not new_code.strip():
                st.error("名称和代码都不能为空。")
            elif not looks_like_real_code(new_code.strip()) and not force_alias_save:
                st.warning("代码看起来不像真实股票代码。若确认无误，请勾选“代码不是标准格式也保存”后再提交。")
            else:
                if not upsert_alias(new_name, new_code):
                    st.session_state["alias_last_message"] = ("warning", "没有保存：名称和代码不能为空，且不能完全相同。")
                else:
                    msg = f"已保存映射：{new_name.strip()} → {new_code.strip()}。"
                    if apply_after_save:
                        applied = apply_aliases_to_portfolio()
                        msg += f" 已回填 {applied['replaced']} 条当前持仓"
                        if applied["skipped_existing"]:
                            msg += f"（{applied['skipped_existing']} 条因目标代码已存在跳过）"
                        msg += "。"
                    st.session_state["alias_last_message"] = ("success", msg)
                st.rerun()

        with st.expander("批量粘贴映射", expanded=False):
            st.caption("每行一条，支持：万华化学 600309，或 万华化学,600309。适合 AKShare 抓取失败时手工快速补齐。")
            bulk_text = st.text_area(
                "粘贴名称和代码",
                placeholder="万华化学 600309\n平安银行 000001\n比亚迪 002594",
                key="alias_bulk_paste_text",
                height=140,
            )
            bulk_apply = st.checkbox("导入后立即回填当前持仓", value=True, key="alias_bulk_paste_apply")
            if st.button("导入粘贴映射", key="alias_bulk_paste_btn", disabled=not bulk_text.strip()):
                written = 0
                skipped = 0
                bad_lines = []
                for line in bulk_text.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    parts = [p.strip() for p in re.split(r"[,，\t ]+", line) if p.strip()]
                    if len(parts) < 2:
                        bad_lines.append(line)
                        continue
                    code = parts[-1]
                    name = "".join(parts[:-1])
                    if not looks_like_real_code(code):
                        bad_lines.append(line)
                        continue
                    if upsert_alias(name, code):
                        written += 1
                    else:
                        skipped += 1
                msg = f"已导入 {written} 条映射"
                if skipped:
                    msg += f"，跳过 {skipped} 条"
                if bulk_apply:
                    applied = apply_aliases_to_portfolio()
                    msg += f"。已回填 {applied['replaced']} 条当前持仓"
                    if applied["skipped_existing"]:
                        msg += f"（{applied['skipped_existing']} 条因目标代码已存在跳过）"
                if bad_lines:
                    msg += f"。有 {len(bad_lines)} 行无法识别，请检查格式。"
                    st.session_state["alias_last_message"] = ("warning", msg)
                else:
                    st.session_state["alias_last_message"] = ("success", msg + "。")
                st.rerun()

        alias_df = read_sql("SELECT stock_name, stock_code, updated_at FROM stock_alias ORDER BY updated_at DESC")
        if alias_df.empty:
            st.info("暂无映射记录。")
        else:
            st.dataframe(
                alias_df.rename(columns={
                    "stock_name": "股票名称",
                    "stock_code": "股票代码",
                    "updated_at": "更新时间",
                }),
                use_container_width=True,
                hide_index=True,
            )

            del_alias_name = st.text_input("输入要删除映射的股票名称", key="del_alias_input")
            confirm_del_alias = st.checkbox(
                "确认删除该映射",
                key="confirm_del_alias",
                disabled=not del_alias_name.strip(),
            )
            if st.button("删除该映射", disabled=not confirm_del_alias):
                exec_sql("DELETE FROM stock_alias WHERE stock_name=?", [del_alias_name.strip()])
                st.success("已删除。")
                st.rerun()

        st.divider()
        st.caption("批量回填：把当前持仓里『代码=名称』的临时记录，根据已维护的映射改成真实代码。")
        df_port = portfolio_df()
        if df_port.empty:
            st.info("当前没有持仓，无需回填。")
        else:
            alias_map = load_alias_map()
            temp_rows = df_port[df_port["stock_code"].astype(str).map(normalize_alias_name) == df_port["stock_name"].astype(str).map(normalize_alias_name)]
            fixable = temp_rows[temp_rows["stock_name"].astype(str).map(normalize_alias_name).isin(alias_map.keys())]
            st.write(f"当前临时代码持仓 {len(temp_rows)} 条，其中 {len(fixable)} 条可根据映射表自动回填。")
            if not fixable.empty:
                preview = fixable[["stock_code", "stock_name"]].copy()
                preview["新代码"] = preview["stock_name"].map(lambda name: alias_map.get(normalize_alias_name(name), ""))
                st.dataframe(
                    preview.rename(columns={"stock_code": "原代码（临时）", "stock_name": "股票名称"}),
                    use_container_width=True,
                    hide_index=True,
                )
                if st.button("执行回填", key="alias_apply"):
                    applied = apply_aliases_to_portfolio()
                    msg = f"已回填 {applied['replaced']} 条持仓。"
                    if applied["skipped_existing"]:
                        msg += f"（{applied['skipped_existing']} 条因目标代码已存在跳过）"
                    st.success(msg)
                    st.rerun()

        st.divider()
        st.subheader("统一代码迁移")
        st.caption("用于把历史里的临时代码统一迁移到真实代码，会同步更新当前持仓、逻辑卡、交易记录和持仓快照。执行前自动备份。")
        mig_c1, mig_c2, mig_c3 = st.columns([2, 2, 2])
        old_code = mig_c1.text_input("旧代码/临时代码", key="code_migrate_old")
        new_code = mig_c2.text_input("新真实代码", key="code_migrate_new")
        merge_mode_label = mig_c3.selectbox("目标代码已存在时", ["跳过迁移", "合并持仓"], key="code_migrate_mode")
        merge_mode = "merge" if merge_mode_label == "合并持仓" else "skip"
        if old_code.strip() and new_code.strip():
            preview = preview_code_migration(old_code, new_code)
            if not preview["valid"]:
                st.warning(preview.get("reason", "旧代码没有匹配到可迁移数据。"))
            else:
                count_df = pd.DataFrame([
                    ["当前持仓", preview["counts"]["portfolio"], preview["target_counts"]["portfolio"]],
                    ["个股逻辑卡", preview["counts"]["stock_thesis"], preview["target_counts"]["stock_thesis"]],
                    ["交易记录", preview["counts"]["trades"], preview["target_counts"]["trades"]],
                    ["持仓快照", preview["counts"]["portfolio_snapshots"], preview["target_counts"]["portfolio_snapshots"]],
                ], columns=["数据表", "旧代码记录数", "新代码已有记录数"])
                st.dataframe(count_df, use_container_width=True, hide_index=True)
                if preview["target_exists"] and merge_mode == "skip":
                    st.info("目标代码已存在，当前策略会跳过迁移。若确认是同一只标的，可选择“合并持仓”。")
                if preview["target_counts"]["stock_thesis"] > 0 and preview["counts"]["stock_thesis"] > 0 and merge_mode == "merge":
                    st.warning("合并时目标代码已有逻辑卡：系统会保留目标逻辑卡，删除旧代码逻辑卡，避免自动拼接后含义混乱。")
                confirm_migrate = st.checkbox("确认执行代码迁移", key="code_migrate_confirm")
                if st.button("执行代码迁移", key="code_migrate_submit", disabled=not confirm_migrate):
                    result = migrate_stock_code(old_code, new_code, merge_mode=merge_mode)
                    if result.get("skipped"):
                        st.warning(f"已跳过：{result.get('reason', '目标代码已存在或旧代码无数据。')}")
                    else:
                        updated = result.get("updated", {})
                        st.success(
                            "迁移完成："
                            f"持仓 {updated.get('portfolio', 0)} 条，"
                            f"逻辑卡 {updated.get('stock_thesis', 0)} 条，"
                            f"交易 {updated.get('trades', 0)} 条，"
                            f"快照 {updated.get('portfolio_snapshots', 0)} 条。"
                        )
                    st.rerun()

    with tab6:
        st.subheader("从行情接口一键更新现价")
        st.caption(
            "数据源：AKShare（免费、无需 token，约 3-15 秒延迟，盘中可能有抖动）。"
            " 临时代码（中文名占位）会被自动跳过——先在【名称→代码映射】维护真实代码再来这里。"
            " 更新前会自动备份数据库，确认后才会写入。"
        )
        last_update_result = st.session_state.pop("price_update_result", None)
        if last_update_result:
            st.success(last_update_result["message"])
            alerts = last_update_result.get("alerts", [])
            if alerts:
                st.write("更新后触发的风险摘要")
                st.dataframe(pd.DataFrame(alerts, columns=["风险类型", "提示内容", "等级"]), use_container_width=True, hide_index=True)
            else:
                st.info("更新后暂无触发的简单风险规则。")

        df_p = portfolio_df()
        if df_p.empty:
            st.info("当前没有持仓，无需更新。")
        else:
            codes_all = df_p["stock_code"].astype(str).tolist()
            real_mask = df_p["stock_code"].astype(str).map(looks_like_real_code)
            real_codes = df_p.loc[real_mask, "stock_code"].astype(str).tolist()
            temp_codes = df_p.loc[~real_mask, "stock_code"].astype(str).tolist()

            c1, c2, c3 = st.columns(3)
            c1.metric("持仓总数", len(codes_all))
            c2.metric("可抓取（真实代码）", len(real_codes))
            c3.metric("需先维护映射", len(temp_codes))

            if temp_codes:
                with st.expander(f"以下 {len(temp_codes)} 只持仓代码不像真实代码，会被跳过"):
                    st.write("、".join(temp_codes[:50]))

            if not real_codes:
                st.warning("当前没有可识别的真实股票代码，请先在【名称→代码映射】里补全。")
            elif st.button("拉取最新价", key="fetch_prices_btn"):
                with st.spinner("正在抓取行情..."):
                    quotes = fetch_latest_prices(real_codes)
                st.session_state["price_update_quotes"] = quotes
                err = getattr(fetch_latest_prices, "_last_error", None)
                if err:
                    st.error(err)
                if not quotes:
                    st.warning("没有抓到任何现价。可能是网络问题或代码格式不对。")
                else:
                    st.success(f"已抓到 {len(quotes)} 只现价。请在下方核对差异后确认写入。")

            quotes = st.session_state.get("price_update_quotes") or {}
            if quotes:
                rows = []
                for _, r in df_p.iterrows():
                    code = str(r["stock_code"])
                    if code not in quotes:
                        continue
                    new_price = quotes[code]["current_price"]
                    old_price = float(r["current_price"]) if pd.notna(r["current_price"]) else 0.0
                    diff = new_price - old_price
                    diff_pct = (diff / old_price * 100) if old_price > 0 else 0.0
                    rows.append({
                        "代码": code,
                        "名称": r["stock_name"],
                        "原现价": round(old_price, 3),
                        "新现价": round(new_price, 3),
                        "涨跌": round(diff, 3),
                        "涨跌幅(%)": round(diff_pct, 2),
                        "数据源": quotes[code].get("source", ""),
                    })
                preview_df = pd.DataFrame(rows)

                # 没抓到的也单独列出来
                missed = [c for c in real_codes if c not in quotes]

                if not preview_df.empty:
                    st.dataframe(preview_df, use_container_width=True, hide_index=True)
                if missed:
                    st.warning(f"以下 {len(missed)} 只代码未抓到现价：" + "、".join(missed[:30]))

                colA, colB = st.columns(2)
                snap_after = colA.checkbox("写入后自动保存今日快照", value=True, key="price_update_snap")
                confirm = colB.checkbox("确认写入新现价（写入前会自动备份）", key="price_update_confirm")
                if st.button("确认更新现价", key="price_update_apply", disabled=not (confirm and not preview_df.empty)):
                    updates = {row["代码"]: row["新现价"] for _, row in preview_df.iterrows()}
                    n = apply_price_updates(updates)
                    snap_n = save_snapshot(date.today()) if snap_after else 0
                    st.session_state.pop("price_update_quotes", None)
                    msg = f"已更新 {n} 条现价。"
                    if snap_after:
                        msg += f" 已保存 {snap_n} 条今日快照。"
                    alerts, _ = build_risk_alerts()
                    st.session_state["price_update_result"] = {"message": msg, "alerts": alerts}
                    st.rerun()


def trades_page():
    st.header("交易记录")
    with st.form("trade_form"):
        c1, c2, c3 = st.columns(3)
        trade_date = c1.date_input("交易日期", value=date.today())
        stock_code = c2.text_input("股票代码")
        stock_name = c3.text_input("股票名称")
        c4, c5, c6, c7 = st.columns(4)
        action = c4.selectbox("方向", ["买入", "卖出"])
        shares = c5.number_input("数量", min_value=0.0, step=100.0)
        price = c6.number_input("价格", min_value=0.0, step=0.01, format="%.3f")
        trade_type = c7.selectbox("交易类型", ["建仓", "加仓", "减仓", "清仓", "做T", "调仓", "纠错", "事件交易", "其他"])
        reason = st.text_area("交易理由", placeholder="为什么买/卖？是否符合原计划？")
        plan = st.text_area("后续计划", placeholder="什么信号继续持有、加仓、减仓或退出？")
        submitted = st.form_submit_button("保存交易")
    if submitted:
        if not stock_code or not stock_name or shares <= 0 or price <= 0:
            st.error("股票代码、股票名称、数量、价格必须填写。")
        else:
            amount = shares * price
            exec_sql(
                """
                INSERT INTO trades
                (trade_date, stock_code, stock_name, action, shares, price, amount, trade_type, reason, plan, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [str(trade_date), stock_code.strip(), stock_name.strip(), action, shares, price, amount, trade_type, reason, plan, datetime.now().strftime("%Y-%m-%d %H:%M:%S")],
            )
            st.success("交易记录已保存。")
            st.rerun()

    st.subheader("交易记录列表")
    df = read_sql("SELECT * FROM trades ORDER BY trade_date DESC, id DESC")
    if df.empty:
        st.info("暂无交易记录。")
    else:
        st.dataframe(display_df(df), use_container_width=True, hide_index=True)
    del_id = st.number_input("输入交易记录 ID 删除", min_value=0, step=1)
    confirm_del_trade = st.checkbox("确认删除该交易记录", key="confirm_del_trade", disabled=del_id <= 0)
    if st.button("删除该交易记录", disabled=not confirm_del_trade) and del_id > 0:
        exec_sql("DELETE FROM trades WHERE id=?", [int(del_id)])
        st.success("已删除。")
        st.rerun()


def reviews_page():
    st.header("每日复盘")
    review_date = st.date_input("复盘日期", value=date.today())
    old = read_sql("SELECT * FROM daily_reviews WHERE review_date=?", [str(review_date)])
    row = old.iloc[0].to_dict() if not old.empty else {}

    with st.form("review_form"):
        market_view = st.text_area("今日市场判断", value=row.get("market_view", ""), height=120)
        operation_summary = st.text_area("今日操作总结", value=row.get("operation_summary", ""), height=120)
        mistakes = st.text_area("今日错误或反思", value=row.get("mistakes", ""), height=120)
        tomorrow_focus = st.text_area("明日重点观察", value=row.get("tomorrow_focus", ""), height=120)
        tomorrow_plan = st.text_area("明日交易计划", value=row.get("tomorrow_plan", ""), height=120)
        submitted = st.form_submit_button("保存复盘")
    if submitted:
        exec_sql(
            """
            INSERT INTO daily_reviews
            (review_date, market_view, operation_summary, mistakes, tomorrow_focus, tomorrow_plan, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(review_date) DO UPDATE SET
                market_view=excluded.market_view,
                operation_summary=excluded.operation_summary,
                mistakes=excluded.mistakes,
                tomorrow_focus=excluded.tomorrow_focus,
                tomorrow_plan=excluded.tomorrow_plan,
                created_at=excluded.created_at
            """,
            [str(review_date), market_view, operation_summary, mistakes, tomorrow_focus, tomorrow_plan, datetime.now().strftime("%Y-%m-%d %H:%M:%S")],
        )
        st.success("复盘已保存。")
        st.rerun()

    st.subheader("历史复盘")
    df = read_sql("SELECT * FROM daily_reviews ORDER BY review_date DESC")
    if df.empty:
        st.info("暂无历史复盘记录。")
    else:
        st.dataframe(display_df(df), use_container_width=True, hide_index=True)


def thesis_page():
    st.header("个股逻辑卡")
    st.caption("条件栏可直接写成“跌到85以下”“100开卖”“盈利50%”“亏损10%”这类短句，系统会在风险提醒页自动触发。需要财报或新闻数据的文字会作为人工复盘信号保留。")
    portfolio = portfolio_df()
    thesis_df = read_sql("SELECT * FROM stock_thesis ORDER BY stock_code")

    if portfolio.empty:
        st.info("当前还没有持仓。先导入或新增持仓后，可以从这里为每只股票补逻辑卡。")
    else:
        existing_codes = set(thesis_df["stock_code"].astype(str)) if not thesis_df.empty else set()
        missing = portfolio[~portfolio["stock_code"].astype(str).isin(existing_codes)]
        c1, c2, c3 = st.columns(3)
        c1.metric("当前持仓数", len(portfolio))
        c2.metric("已有逻辑卡", len(existing_codes))
        c3.metric("待补逻辑卡", len(missing))

        if not missing.empty:
            st.subheader("待补逻辑卡")
            st.dataframe(
                display_df(missing, ["stock_name", "market_value", "profit_loss_pct", "position_pct", "tag", "note"]),
                use_container_width=True,
                hide_index=True,
            )

    stock_options = ["手动输入"]
    if not portfolio.empty:
        stock_options += [
            f"{r['stock_code']} - {r['stock_name']}"
            for _, r in portfolio.iterrows()
        ]
    selected = st.selectbox("从当前持仓选择股票", stock_options)

    selected_code = ""
    selected_name = ""
    if selected != "手动输入":
        selected_code = selected.split(" - ", 1)[0]
        match = portfolio[portfolio["stock_code"].astype(str) == selected_code]
        if not match.empty:
            selected_name = str(match.iloc[0]["stock_name"])

    old = pd.DataFrame()
    if selected_code:
        old = read_sql("SELECT * FROM stock_thesis WHERE stock_code=?", [selected_code])
    row = old.iloc[0].to_dict() if not old.empty else {}

    with st.form("thesis_form"):
        c1, c2 = st.columns(2)
        stock_code = c1.text_input("股票代码", value=row.get("stock_code", selected_code))
        stock_name = c2.text_input("股票名称", value=row.get("stock_name", selected_name))
        buy_reason = st.text_area("买入逻辑", value=row.get("buy_reason", ""))
        hold_reason = st.text_area("当前持有逻辑", value=row.get("hold_reason", ""))
        wrong_signal = st.text_area("看错信号 / 逻辑失效信号", value=row.get("wrong_signal", ""))
        add_condition = st.text_area("加仓条件", value=row.get("add_condition", ""))
        reduce_condition = st.text_area("减仓条件", value=row.get("reduce_condition", ""))
        sell_condition = st.text_area("清仓条件", value=row.get("sell_condition", ""))
        note = st.text_area("备注", value=row.get("note", ""))
        submitted = st.form_submit_button("保存逻辑卡")
    if submitted:
        if not stock_code or not stock_name:
            st.error("股票代码和股票名称不能为空。")
        else:
            exec_sql(
                """
                INSERT INTO stock_thesis
                (stock_code, stock_name, buy_reason, hold_reason, wrong_signal, add_condition, reduce_condition, sell_condition, note, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(stock_code) DO UPDATE SET
                    stock_name=excluded.stock_name,
                    buy_reason=excluded.buy_reason,
                    hold_reason=excluded.hold_reason,
                    wrong_signal=excluded.wrong_signal,
                    add_condition=excluded.add_condition,
                    reduce_condition=excluded.reduce_condition,
                    sell_condition=excluded.sell_condition,
                    note=excluded.note,
                    updated_at=excluded.updated_at
                """,
                [stock_code.strip(), stock_name.strip(), buy_reason, hold_reason, wrong_signal, add_condition, reduce_condition, sell_condition, note, datetime.now().strftime("%Y-%m-%d %H:%M:%S")],
            )
            st.success("逻辑卡已保存。")
            thesis_df = read_sql("SELECT * FROM stock_thesis ORDER BY stock_code")

    st.subheader("逻辑卡列表")
    if thesis_df.empty:
        st.info("暂无逻辑卡。")
    else:
        selected_codes = []
        header = st.columns([0.6, 0.8, 1.2, 1.2, 3.2, 2.2, 2.2])
        header[0].markdown("**选择**")
        header[1].markdown("**编号**")
        header[2].markdown("**股票代码**")
        header[3].markdown("**股票名称**")
        header[4].markdown("**买入逻辑**")
        header[5].markdown("**加仓条件**")
        header[6].markdown("**备注**")
        st.divider()

        for _, r in thesis_df.iterrows():
            code = str(r["stock_code"])
            row_cols = st.columns([0.6, 0.8, 1.2, 1.2, 3.2, 2.2, 2.2])
            checked = row_cols[0].checkbox("选择", key=f"thesis_select_{code}", label_visibility="collapsed")
            if checked:
                selected_codes.append(code)
            row_cols[1].write(int(r["id"]))
            row_cols[2].write(code)
            row_cols[3].write(r["stock_name"])
            row_cols[4].write(r["buy_reason"] or "")
            row_cols[5].write(r["add_condition"] or "")
            row_cols[6].write(r["note"] or "")

        a1, a2, a3 = st.columns([1, 1, 4])
        with a1:
            confirm_delete = st.checkbox("确认删除", key="confirm_delete_thesis_rows", disabled=not selected_codes)
        with a2:
            if st.button("删除选中", disabled=not selected_codes or not confirm_delete):
                placeholders = ",".join("?" for _ in selected_codes)
                exec_sql(f"DELETE FROM stock_thesis WHERE stock_code IN ({placeholders})", selected_codes)
                st.success(f"已删除 {len(selected_codes)} 张逻辑卡。")
                st.rerun()
        with a3:
            if selected_codes:
                export_df = thesis_df[thesis_df["stock_code"].astype(str).isin(selected_codes)]
                st.download_button(
                    "导出选中",
                    data=excel_bytes({"选中逻辑卡": display_df(export_df)}),
                    file_name=f"selected_thesis_{date.today()}.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            else:
                st.button("导出选中", disabled=True)


def risk_page():
    st.header("简单风险提醒")
    thresholds = get_risk_thresholds()

    with st.expander("调整告警阈值", expanded=False):
        st.caption("修改后立即生效并写入数据库。点『恢复默认』可清除自定义值。")
        c1, c2 = st.columns(2)
        new_max_holdings = c1.number_input(
            "持仓数量上限（超过则告警）",
            min_value=1, max_value=200, step=1,
            value=int(thresholds["max_holdings"]),
        )
        new_single_pos = c2.number_input(
            "单票仓位占比上限（%）",
            min_value=1.0, max_value=100.0, step=1.0,
            value=float(thresholds["single_position_pct"]),
        )
        new_single_loss = c1.number_input(
            "单票亏损告警阈值（%，负数）",
            min_value=-100.0, max_value=0.0, step=1.0,
            value=float(thresholds["single_loss_pct"]),
        )
        new_industry = c2.number_input(
            "单一行业仓位上限（%）",
            min_value=10.0, max_value=100.0, step=1.0,
            value=float(thresholds["industry_concentration_pct"]),
        )
        b1, b2, _ = st.columns([1, 1, 4])
        if b1.button("保存阈值"):
            set_setting("risk.max_holdings", int(new_max_holdings))
            set_setting("risk.single_position_pct", float(new_single_pos))
            set_setting("risk.single_loss_pct", float(new_single_loss))
            set_setting("risk.industry_concentration_pct", float(new_industry))
            st.success("阈值已保存。")
            st.rerun()
        if b2.button("恢复默认"):
            for key in DEFAULT_RISK_THRESHOLDS:
                exec_sql("DELETE FROM app_settings WHERE key=?", [f"risk.{key}"])
            st.success("已恢复默认阈值。")
            st.rerun()

    alerts, df = build_risk_alerts()

    if df.empty:
        st.info("当前没有持仓，暂无风险提醒。")
        return

    if not alerts:
        st.success("暂无触发的简单风险规则。")
    else:
        alert_df = pd.DataFrame(alerts, columns=["风险类型", "提示内容", "等级"])
        st.dataframe(alert_df, use_container_width=True, hide_index=True)

    st.caption("说明：本页是规则提醒，不构成投资建议。后续可接入新闻、公告、行情和 AI 分析。")


def export_page():
    st.header("数据导出")
    sheets = {
        "当前持仓": portfolio_df(),
        "持仓快照": read_sql("SELECT * FROM portfolio_snapshots ORDER BY snapshot_date DESC, stock_code"),
        "交易记录": read_sql("SELECT * FROM trades ORDER BY trade_date DESC, id DESC"),
        "每日复盘": read_sql("SELECT * FROM daily_reviews ORDER BY review_date DESC"),
        "个股逻辑卡": read_sql("SELECT * FROM stock_thesis ORDER BY stock_code"),
    }
    data = excel_bytes(sheets)
    st.download_button(
        label="下载全部数据 Excel",
        data=data,
        file_name=f"stock_review_export_{date.today()}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    st.write("数据库文件位置：", str(DB_PATH))
    st.warning(f"建议定期备份 {DB_PATH}。")

    st.divider()
    st.subheader("数据库备份与恢复")
    st.caption(
        f"每次导入持仓前会自动备份到 {BACKUP_DIR}，最多保留 {BACKUP_KEEP} 份。"
        " 如果误导入造成数据错误，可在下方选择一个备份恢复。"
    )

    c1, c2 = st.columns([1, 3])
    with c1:
        if st.button("立即手动备份"):
            target = backup_db("manual")
            if target:
                st.success(f"已备份：{target.name}")
            else:
                st.info("当前数据库为空，未生成备份。")

    backups = list_backups()
    if not backups:
        st.info("暂无备份。")
    else:
        df_backups = pd.DataFrame(
            [
                {
                    "文件名": p.name,
                    "时间": ts.strftime("%Y-%m-%d %H:%M:%S"),
                    "原因": reason or "-",
                    "大小(KB)": round(size / 1024, 1),
                }
                for p, ts, reason, size in backups
            ]
        )
        st.dataframe(df_backups, use_container_width=True, hide_index=True)

        labels = [f"{p.name}（{ts:%Y-%m-%d %H:%M:%S}，{reason or '-'}）" for p, ts, reason, _ in backups]
        choice = st.selectbox("选择要恢复的备份", labels, key="restore_choice")
        chosen_path = backups[labels.index(choice)][0] if choice else None
        confirm_restore = st.checkbox(
            "我已确认：恢复会覆盖当前数据库（恢复前会自动再备份一次当前库）",
            key="confirm_restore_db",
        )
        if st.button("从该备份恢复", disabled=not (chosen_path and confirm_restore)):
            try:
                safety = restore_db(chosen_path)
                msg = f"已从 {chosen_path.name} 恢复。"
                if safety:
                    msg += f" 恢复前的当前库已另存为：{safety.name}。"
                st.success(msg)
                st.rerun()
            except Exception as exc:
                st.error(f"恢复失败：{exc}")


def main():
    init_db()
    st.sidebar.title(APP_TITLE)
    st.sidebar.caption("本地自用简版，不含自动交易功能。")
    if "current_page" not in st.session_state:
        st.session_state["current_page"] = "首页"
    page = st.sidebar.radio(
        "菜单",
        PAGES,
        index=PAGES.index(st.session_state["current_page"]) if st.session_state["current_page"] in PAGES else 0,
        key="current_page",
    )
    if page == "首页":
        dashboard_page()
    elif page == "持仓管理":
        portfolio_page()
    elif page == "交易记录":
        trades_page()
    elif page == "每日复盘":
        reviews_page()
    elif page == "个股逻辑卡":
        thesis_page()
    elif page == "风险提醒":
        risk_page()
    elif page == "数据导出":
        export_page()

    st.sidebar.markdown("---")
    st.sidebar.caption("提示：先用 2-4 周，再考虑加 OCR、行情、新闻和 AI。")


if __name__ == "__main__":
    main()
