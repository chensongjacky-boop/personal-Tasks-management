#!/usr/bin/env python3
"""在飞书多维表格里搭建“个人进度追踪一览表”的 4 张表和常用视图。

用法：
    export FEISHU_APP_TOKEN=<多维表格链接里 /base/ 后面那一串>
    # 授权二选一：
    export FEISHU_APP_ID=... FEISHU_APP_SECRET=...      # 脚本自动换取 tenant_access_token
    export FEISHU_TOKEN=...                             # 或直接给一个 tenant/user access token
    python3 scripts/feishu_setup.py

可重复运行：已存在的表、字段、视图会跳过，不会重复创建。
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = "https://open.feishu.cn/open-apis"

# 字段类型（见飞书开放平台“字段编辑指南”）
TEXT, NUMBER, SELECT, MULTI, DATE, CHECKBOX, URL = 1, 2, 3, 4, 5, 7, 15
LINK_ONE_WAY, LINK_TWO_WAY, CREATED_TIME = 18, 21, 1001


def opts(*names):
    return {"options": [{"name": n, "color": i} for i, n in enumerate(names)]}


DAY = {"date_formatter": "yyyy/MM/dd", "auto_fill": False}
DAY_TIME = {"date_formatter": "yyyy/MM/dd HH:mm", "auto_fill": False}
INT = {"formatter": "0"}
PCT = {"formatter": "0%"}

STATUS = opts("未开始", "进行中", "受阻", "已完成", "待复习", "已放弃")
SOURCE = opts("滴答清单", "项目资料", "手动")
LEARN_TYPE = opts("书籍", "课程", "视频", "文章", "代码项目", "练习")

# 每张表：名称、字段列表（第一个是索引字段）。"$项目表" 在运行时替换成项目表的 table_id。
TABLES = [
    ("项目表", [
        ("项目名称", TEXT, None),
        ("状态", SELECT, opts("未开始", "进行中", "受阻", "已完成", "已放弃")),
        ("项目进度", NUMBER, PCT),
        ("已完成任务数", NUMBER, INT),
        ("任务总数", NUMBER, INT),
        ("截止日期", DATE, DAY),
        ("下个里程碑", TEXT, None),
        ("里程碑日期", DATE, DAY),
        ("是否落后", CHECKBOX, None),
        ("下一步", TEXT, None),
        ("阻碍", TEXT, None),
        ("来源", SELECT, SOURCE),
        ("来源位置", TEXT, None),
        ("来源ID", TEXT, None),
        ("笔记", TEXT, None),
        ("最后同步时间", DATE, DAY_TIME),
    ]),
    ("内容表", [
        ("名称", TEXT, None),
        ("大类", SELECT, opts("任务", "学习", "待确认")),
        ("来源", SELECT, SOURCE),
        ("来源位置", TEXT, None),
        ("原始链接", URL, None),
        ("来源ID", TEXT, None),
        ("所属项目", LINK_TWO_WAY, {"table_id": "$项目表", "multiple": False, "back_field_name": "下属内容"}),
        ("状态", SELECT, STATUS),
        ("已完成量", NUMBER, INT),
        ("总量", NUMBER, INT),
        ("进度", NUMBER, PCT),
        ("截止日期", DATE, DAY),
        ("下一步", TEXT, None),
        ("阻碍", TEXT, None),
        ("学习类型", SELECT, LEARN_TYPE),
        ("主题标签", TEXT, None),
        ("下次复习日期", DATE, DAY),
        ("笔记", TEXT, None),
        ("开始日期", DATE, DAY),
        ("完成日期", DATE, DAY),
        ("最后同步时间", DATE, DAY_TIME),
        ("创建时间", CREATED_TIME, {"date_formatter": "yyyy/MM/dd"}),
    ]),
    ("识别规则表", [
        ("规则说明", TEXT, None),
        ("匹配方式", SELECT, opts("清单名", "标签", "网址", "标题关键词")),
        ("匹配内容", TEXT, None),
        ("归为大类", SELECT, opts("项目", "任务", "学习")),
        ("学习类型", SELECT, LEARN_TYPE),
        ("所属项目", LINK_ONE_WAY, {"table_id": "$项目表", "multiple": False}),
        ("启用", CHECKBOX, None),
    ]),
    ("每日快照表", [
        ("快照", TEXT, None),
        ("日期", DATE, DAY),
        ("项目", LINK_ONE_WAY, {"table_id": "$项目表", "multiple": False}),
        ("进度", NUMBER, PCT),
        ("已完成数", NUMBER, INT),
        ("任务总数", NUMBER, INT),
        ("受阻数", NUMBER, INT),
    ]),
]

# 视图：(表名, 视图名, 类型, 筛选条件[(字段名, 运算符, [选项名...])])
VIEWS = [
    ("项目表", "项目看板", "grid", []),
    ("项目表", "项目时间线", "gantt", []),
    ("项目表", "进行中的项目", "grid", [("状态", "is", ["进行中"]), ("状态", "is", ["受阻"])]),
    ("内容表", "总览", "grid", [("状态", "is", ["进行中"]), ("状态", "is", ["受阻"])]),
    ("内容表", "状态看板", "kanban", []),
    ("内容表", "今日任务", "grid", [("大类", "is", ["任务"])]),
    ("内容表", "受阻清单", "grid", [("状态", "is", ["受阻"])]),
    ("内容表", "学习进度", "grid", [("大类", "is", ["学习"])]),
    ("内容表", "待确认", "grid", [("大类", "is", ["待确认"])]),
    ("内容表", "归档", "grid", [("状态", "is", ["已完成"])]),
    ("内容表", "快速添加", "form", []),
    ("识别规则表", "全部规则", "grid", []),
    ("每日快照表", "全部快照", "grid", []),
]
# 有两个条件且同一字段的视图（总览、进行中的项目）用“或”，其余用“且”
OR_VIEWS = {"总览", "进行中的项目"}


def get_token():
    if os.environ.get("FEISHU_TOKEN"):
        return os.environ["FEISHU_TOKEN"]
    app_id, secret = os.environ.get("FEISHU_APP_ID"), os.environ.get("FEISHU_APP_SECRET")
    if app_id and secret:
        r = call("POST", "/auth/v3/tenant_access_token/internal",
                 {"app_id": app_id, "app_secret": secret}, token=None)
        return r["tenant_access_token"]
    # 在代理注入授权头的环境里运行时，这里给一个占位值，真实令牌由代理替换
    return "placeholder"


def call(method, path, body=None, token="", retries=3):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header("Content-Type", "application/json; charset=utf-8")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                out = json.loads(resp.read())
        except urllib.error.HTTPError as e:
            out = json.loads(e.read() or b"{}")
        code = out.get("code", 0)
        if code in (1254290, 1254291, 1254607) and attempt < retries - 1:  # 太快 / 写冲突 / 未就绪
            time.sleep(1 + attempt)
            continue
        if code not in (0, None):
            raise RuntimeError(f"{method} {path} 失败：code={code} msg={out.get('msg')}")
        time.sleep(0.3)  # 官方建议同一张表不要并发、放慢写入
        return out.get("data", out) if "tenant_access_token" not in out else out


def list_all(path, token):
    items, page = [], None
    while True:
        q = "?page_size=100" + (f"&page_token={page}" if page else "")
        d = call("GET", path + q, token=token)
        items += d.get("items") or []
        if not d.get("has_more"):
            return items
        page = d.get("page_token")


def field_body(name, ftype, prop, table_ids):
    body = {"field_name": name, "type": ftype}
    if prop:
        prop = dict(prop)
        if prop.get("table_id", "").startswith("$"):
            prop["table_id"] = table_ids[prop["table_id"][1:]]
        body["property"] = prop
    return body


def main():
    app = os.environ.get("FEISHU_APP_TOKEN")
    if not app:
        sys.exit("请先设置 FEISHU_APP_TOKEN（多维表格链接里 /base/ 后面那一串）")
    token = get_token()
    root = f"/bitable/v1/apps/{app}/tables"

    existing = {t["name"]: t["table_id"] for t in list_all(root, token)}
    table_ids = dict(existing)

    for tname, fields in TABLES:
        if tname not in table_ids:
            # 先只带索引字段建表，其余字段逐个加（关联字段需要别的表先存在）
            idx_name, idx_type, idx_prop = fields[0]
            d = call("POST", root, {"table": {
                "name": tname, "default_view_name": "全部",
                "fields": [field_body(idx_name, idx_type, idx_prop, table_ids)]}}, token)
            table_ids[tname] = d["table_id"]
            print(f"已创建表：{tname}")
        else:
            print(f"表已存在，补齐字段：{tname}")

    for tname, fields in TABLES:
        tid = table_ids[tname]
        have = {f["field_name"] for f in list_all(f"{root}/{tid}/fields", token)}
        for name, ftype, prop in fields[1:]:
            if name in have:
                continue
            call("POST", f"{root}/{tid}/fields", field_body(name, ftype, prop, table_ids), token)
            print(f"  + {tname}.{name}")

    failed_filters = []
    for tname, vname, vtype, conds in VIEWS:
        tid = table_ids[tname]
        views = {v["view_name"]: v["view_id"] for v in list_all(f"{root}/{tid}/views", token)}
        if vname in views:
            vid = views[vname]
        else:
            vid = call("POST", f"{root}/{tid}/views", {"view_name": vname, "view_type": vtype}, token)["view"]["view_id"]
            print(f"  + 视图 {tname} / {vname}")
        if not conds:
            continue
        fields = {f["field_name"]: f for f in list_all(f"{root}/{tid}/fields", token)}
        conditions = []
        for fname, op, names in conds:
            f = fields[fname]
            ids = [o["id"] for o in (f.get("property") or {}).get("options", []) if o["name"] in names]
            conditions.append({"field_id": f["field_id"], "operator": op, "value": json.dumps(ids)})
        try:
            call("PATCH", f"{root}/{tid}/views/{vid}", {"property": {"filter_info": {
                "conjunction": "or" if vname in OR_VIEWS else "and", "conditions": conditions}}}, token)
        except RuntimeError as e:
            failed_filters.append(f"{tname} / {vname}：{e}")

    print("\n完成。表 ID：", json.dumps({k: table_ids[k] for k, _ in TABLES}, ensure_ascii=False))
    if failed_filters:
        print("以下视图的筛选条件没设成功，需要在飞书里手动设置：")
        for line in failed_filters:
            print("  -", line)


if __name__ == "__main__":
    main()
