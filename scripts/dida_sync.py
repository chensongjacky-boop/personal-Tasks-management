#!/usr/bin/env python3
"""把滴答清单的内容同步到飞书多维表格的“个人进度追踪一览表”。

做的事：
  1. 读飞书“识别规则表”里启用的规则
  2. 读滴答清单所有未关闭清单（含收件箱）里的未完成任务，和近期已完成任务
  3. 按规则判断大类：项目 / 任务 / 学习 / 待确认 / 不追踪
  4. 项目清单 → 项目表一行（自动算进度）；其余任务 → 内容表，并挂到所属项目
  5. 每天给每个项目写一行每日快照

只写“自动”字段；下一步、阻碍、笔记等手填字段从不覆盖。可重复运行，靠“来源ID”去重。

环境变量：
  FEISHU_APP_TOKEN   多维表格链接里 /base/ 后面那一串
  FEISHU_APP_ID / FEISHU_APP_SECRET   飞书自建应用凭证
  DIDA_TOKEN         滴答清单 API 口令（在代理注入凭证的环境里可填 proxy-injected）
  DIDA_HOST          默认 api.dida365.com（国际版填 api.ticktick.com）
"""
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

FEISHU = "https://open.feishu.cn/open-apis"
DIDA = "https://" + os.environ.get("DIDA_HOST", "api.dida365.com") + "/open/v1"
NOW = int(time.time() * 1000)
TODAY = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d")

URL_TYPES = [("bilibili.com", "视频"), ("youtube.com", "视频"), ("youtu.be", "视频"),
             ("mp.weixin.qq.com", "文章"), ("zhihu.com", "文章"), ("github.com", "代码项目"),
             ("coursera.org", "课程"), ("geekbang.org", "课程"), ("study.163.com", "课程")]


# ---------- HTTP ----------
def http(method, url, body=None, headers=None, retries=3):
    data = json.dumps(body).encode() if body is not None else None
    for attempt in range(retries):
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Content-Type", "application/json; charset=utf-8")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                out = json.loads(raw)
            except ValueError:
                out = {"code": e.code, "msg": raw[:200].decode(errors="replace")}
            if e.code >= 500 and attempt < retries - 1:
                time.sleep(2)
                continue
            return out


class Feishu:
    def __init__(self, app):
        r = http("POST", FEISHU + "/auth/v3/tenant_access_token/internal",
                 {"app_id": os.environ["FEISHU_APP_ID"], "app_secret": os.environ["FEISHU_APP_SECRET"]})
        self.h = {"Authorization": "Bearer " + r["tenant_access_token"]}
        self.root = f"{FEISHU}/bitable/v1/apps/{app}/tables"
        self.tables = {t["name"]: t["table_id"] for t in self._get(self.root + "?page_size=100")["items"]}

    def _call(self, method, url, body=None):
        for attempt in range(4):
            out = http(method, url, body, self.h) or {}
            code = out.get("code", 0)
            if code in (1254290, 1254291, 1254607) and attempt < 3:  # 太快 / 写冲突 / 未就绪
                time.sleep(1 + attempt)
                continue
            if code != 0:
                raise RuntimeError(f"飞书 {method} {url.split('/tables')[-1]} 失败：{code} {out.get('msg')}")
            time.sleep(0.4)  # 同一张表串行、放慢写入
            return out.get("data") or {}

    def _get(self, url):
        return self._call("GET", url)

    def records(self, table):
        tid, items, page = self.tables[table], [], None
        while True:
            url = f"{self.root}/{tid}/records/search?page_size=500" + (f"&page_token={page}" if page else "")
            d = self._call("POST", url, {})
            items += d.get("items") or []
            if not d.get("has_more"):
                return items
            page = d.get("page_token")

    def create(self, table, rows):
        ids = []
        for i in range(0, len(rows), 200):
            d = self._call("POST", f"{self.root}/{self.tables[table]}/records/batch_create",
                           {"records": [{"fields": r} for r in rows[i:i + 200]]})
            ids += [r["record_id"] for r in d["records"]]
        return ids

    def update(self, table, updates):  # [(record_id, fields)]
        for i in range(0, len(updates), 200):
            self._call("POST", f"{self.root}/{self.tables[table]}/records/batch_update",
                       {"records": [{"record_id": rid, "fields": f} for rid, f in updates[i:i + 200]]})


def txt(v):
    """把飞书读回来的各种字段值转成普通字符串。"""
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    if isinstance(v, list):
        return "".join(txt(x) for x in v)
    if isinstance(v, dict):
        return v.get("text") or v.get("link") or ""
    return str(v)


def links(v):
    if isinstance(v, dict):
        return v.get("link_record_ids") or []
    if isinstance(v, list):
        return [x.get("record_ids", [None])[0] if isinstance(x, dict) and "record_ids" in x else x for x in v]
    return []


# ---------- 滴答清单 ----------
def dida(method, path, body=None):
    tok = os.environ.get("DIDA_TOKEN", "proxy-injected")
    out = http(method, DIDA + path, body, {"Authorization": "Bearer " + tok})
    time.sleep(0.2)
    if isinstance(out, dict) and out.get("code") not in (None, 0) and "errorCode" not in out and "id" not in out:
        raise RuntimeError(f"滴答清单 {path} 失败：{out}")
    if isinstance(out, dict) and out.get("errorCode"):
        raise RuntimeError(f"滴答清单 {path} 失败：{out}")
    return out


def ms(s):
    if not s:
        return None
    s = re.sub(r"\.\d+", "", s)
    return int(dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%S%z").timestamp() * 1000)


def iso(d):
    return d.strftime("%Y-%m-%dT%H:%M:%S.000+0000")


# ---------- 规则 ----------
def load_rules(fs):
    rules = []
    for r in fs.records("识别规则表"):
        f = r["fields"]
        if not f.get("启用"):
            continue
        rules.append({"how": txt(f.get("匹配方式")), "what": txt(f.get("匹配内容")).strip(),
                      "cat": txt(f.get("归为大类")), "ltype": txt(f.get("学习类型")),
                      "project": (links(f.get("所属项目")) or [None])[0]})
    return rules


def list_category(rules, name):
    for r in rules:
        if r["how"] == "清单名" and r["what"] == name:
            return r
    for r in rules:
        if r["how"] == "清单名" and r["what"] == "*":
            return r
    return None


def task_rule(rules, task):
    title, body = task.get("title") or "", (task.get("content") or "") + (task.get("desc") or "")
    tags = [t.lower() for t in task.get("tags") or []]
    for r in rules:
        w = r["what"].lower().lstrip("#")
        if not w:
            continue
        if r["how"] == "标签" and w in tags:
            return r
        if r["how"] == "网址" and w in (title + body).lower():
            return r
        if r["how"] == "标题关键词" and w in title.lower():
            return r
    return None


def first_url(task):
    m = re.search(r"https?://[^\s)\]>\"'，。]+", (task.get("title") or "") + " " + (task.get("content") or ""))
    return m.group(0) if m else None


# ---------- 主流程 ----------
def main():
    app = os.environ.get("FEISHU_APP_TOKEN") or sys.exit("请设置 FEISHU_APP_TOKEN")
    fs = Feishu(app)
    rules = load_rules(fs)
    print(f"读取识别规则 {len(rules)} 条")

    projects = [p for p in dida("GET", "/project") if not p.get("closed")]
    projects.append({"id": "inbox", "name": "收件箱"})
    start = iso(dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=90))
    end = iso(dt.datetime.now(dt.timezone.utc))

    # 现有行，按来源ID索引
    proj_rows = {txt(r["fields"].get("来源ID")): r for r in fs.records("项目表")}
    item_rows = {txt(r["fields"].get("来源ID")): r for r in fs.records("内容表")}

    stats = {"跳过清单": [], "新增项目": 0, "更新项目": 0, "新增": 0, "更新": 0, "标记完成": 0}
    proj_record = {}     # 滴答清单清单 id → 项目表 record_id
    proj_counts = {}
    seen, completed_by_id = set(), {}
    new_items, upd_items, pending = [], [], []

    for p in projects:
        lr = list_category(rules, p["name"])
        lcat = lr["cat"] if lr else "待确认"
        if lcat == "不追踪":
            stats["跳过清单"].append(p["name"])
            continue
        data = dida("GET", f"/project/{p['id']}/data") or {}
        undone = data.get("tasks") or []
        done = []
        if p["id"] != "inbox":
            done = dida("POST", "/task/completed", {"projectIds": [p["id"]], "startDate": start, "endDate": end}) or []
        for t in done:
            completed_by_id[t["id"]] = t

        if lcat == "项目":
            total, ndone = len(undone) + len(done), len(done)
            fields = {"项目名称": p["name"], "来源": "滴答清单", "来源位置": "清单：" + p["name"],
                      "来源ID": p["id"], "已完成任务数": ndone, "任务总数": total,
                      "项目进度": round(ndone / total, 4) if total else 0, "最后同步时间": NOW}
            proj_counts[p["id"]] = (p["name"], ndone, total)
            if p["id"] in proj_rows:
                fs.update("项目表", [(proj_rows[p["id"]]["record_id"], fields)])
                proj_record[p["id"]] = proj_rows[p["id"]]["record_id"]
                stats["更新项目"] += 1
            else:
                fields["状态"] = "进行中"
                proj_record[p["id"]] = fs.create("项目表", [fields])[0]
                stats["新增项目"] += 1

        for t in undone:
            seen.add(t["id"])
            tr = task_rule(rules, t)
            cat = tr["cat"] if tr and tr["cat"] not in ("", "项目", "不追踪") else ("任务" if lcat == "项目" else lcat)
            if tr and tr["cat"] == "不追踪":
                continue
            items = t.get("items") or []
            n_done = sum(1 for i in items if i.get("status") == 2)
            url = first_url(t)
            ltype = (tr or {}).get("ltype") or next((v for k, v in URL_TYPES if url and k in url), "")
            project_id = proj_record.get(p["id"]) or (tr or {}).get("project") or (lr or {}).get("project")
            auto = {"名称": t.get("title") or "(无标题)", "来源": "滴答清单", "来源位置": "清单：" + p["name"],
                    "来源ID": t["id"], "最后同步时间": NOW}
            if t.get("dueDate"):
                auto["截止日期"] = ms(t["dueDate"])
            if t.get("tags"):
                auto["主题标签"] = "、".join(t["tags"])
            if items:
                auto.update({"已完成量": n_done, "总量": len(items), "进度": round(n_done / len(items), 4)})
            if url:
                auto["原始链接"] = {"text": url[:80], "link": url}
            row = item_rows.get(t["id"])
            if row:
                cur = row["fields"]
                if txt(cur.get("大类")) == "待确认" and cat != "待确认":
                    auto["大类"] = cat
                if not links(cur.get("所属项目")) and project_id:
                    auto["所属项目"] = [project_id]
                if txt(cur.get("状态")) == "已完成":  # 在滴答清单里又被取消完成
                    auto["状态"] = "进行中" if n_done else "未开始"
                upd_items.append((row["record_id"], auto))
            else:
                auto.update({"大类": cat, "状态": "进行中" if n_done else "未开始"})
                if cat == "学习" and ltype:
                    auto["学习类型"] = ltype
                if project_id:
                    auto["所属项目"] = [project_id]
                new_items.append(auto)

    # 表里有、但这次不在未完成列表里的：如果在已完成列表里，就标完成
    for sid, row in item_rows.items():
        if sid in seen or txt(row["fields"].get("来源")) != "滴答清单" or sid not in completed_by_id:
            continue
        if txt(row["fields"].get("状态")) != "已完成":
            t = completed_by_id[sid]
            upd_items.append((row["record_id"], {"状态": "已完成", "完成日期": ms(t.get("completedTime")) or NOW,
                                                 "最后同步时间": NOW}))
            stats["标记完成"] += 1

    if new_items:
        fs.create("内容表", new_items)
    if upd_items:
        fs.update("内容表", upd_items)
    stats["新增"], stats["更新"] = len(new_items), len(upd_items) - stats["标记完成"]

    # 每日快照：每个项目每天一行
    snaps = {txt(r["fields"].get("快照")) for r in fs.records("每日快照表")}
    snap_rows = []
    for pid, (name, ndone, total) in proj_counts.items():
        key = f"{TODAY} {name}"
        if key not in snaps:
            snap_rows.append({"快照": key, "日期": NOW, "项目": [proj_record[pid]],
                              "进度": round(ndone / total, 4) if total else 0,
                              "已完成数": ndone, "任务总数": total})
    if snap_rows:
        fs.create("每日快照表", snap_rows)

    print(json.dumps(stats, ensure_ascii=False, indent=1))
    print(f"每日快照新增 {len(snap_rows)} 行")


if __name__ == "__main__":
    main()
