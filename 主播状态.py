#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""主播状态 —— 一个只看"谁在播"的小页面。

双击运行会在本地起一个只给自己用的服务（127.0.0.1:8931），浏览器里就是一个列表：
关注的主播、当前是直播 / 录播 / 未开播、点一下直达直播间。

支持斗鱼、虎牙、B站。数据存在浏览器本地，不联网上传任何东西。
"""

import gzip
import http.cookiejar
import json
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

PORT_BASE = 8931
PORT_MAX = 8940

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36")

OPENER = urllib.request.build_opener()

PLATFORMS = {
    "douyu": {"name": "斗鱼", "home": "https://www.douyu.com/"},
    "huya": {"name": "虎牙", "home": "https://www.huya.com/"},
    "bilibili": {"name": "B站", "home": "https://live.bilibili.com/"},
    "douyin": {"name": "抖音", "home": "https://live.douyin.com/"},
}

# ---------- 抖音：必须带 cookie，而且要走直连（不能过代理） ----------
_dy_jar = http.cookiejar.CookieJar()
_dy_opener = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    urllib.request.HTTPCookieProcessor(_dy_jar),
)
_dy_lock = threading.Lock()


def _dy_cookie_ready():
    for c in _dy_jar:
        if c.name in ("ttwid", "UIFID_TEMP"):
            return True
    return False


def _dy_room(rid):
    q = urllib.parse.urlencode({
        "aid": "6383", "app_name": "douyin_web", "live_id": "1",
        "device_platform": "web", "language": "zh-CN", "enter_from": "web_live",
        "cookie_enabled": "true", "screen_width": "1920", "screen_height": "1080",
        "browser_language": "zh-CN", "browser_platform": "Win32",
        "browser_name": "Chrome", "browser_version": "131.0.0.0",
        "web_rid": rid,
    })
    req = urllib.request.Request(
        "https://live.douyin.com/webcast/room/web/enter/?" + q, headers={
            "User-Agent": UA,
            "Referer": "https://live.douyin.com/",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
        })
    with _dy_opener.open(req, timeout=25) as resp:
        return json.loads(resp.read().decode("utf-8", "ignore"))


def _dy_room_locked(rid):
    with _dy_lock:
        if not _dy_cookie_ready():
            try:
                _dy_opener.open(urllib.request.Request(
                    "https://live.douyin.com/", headers={"User-Agent": UA}), timeout=25).read()
            except Exception:
                pass
        data = _dy_room(rid)
        if data.get("status_code") not in (0, None):
            # cookie 过期就重新拿一次再试
            try:
                _dy_opener.open(urllib.request.Request(
                    "https://live.douyin.com/", headers={"User-Agent": UA}), timeout=25).read()
            except Exception:
                pass
            data = _dy_room(rid)
    return data


def _dy_probe(rid):
    """抖音没有"录播"这种状态，只有 在播 / 没播"""
    data = _dy_room_locked(rid)
    if data.get("status_code") not in (0, None):
        raise RuntimeError(str((data.get("data") or {}).get("prompts") or
                               ("抖音返回 %s" % data.get("status_code")))[:100])
    rooms = ((data.get("data") or {}).get("data") or [])
    if not rooms:
        raise RuntimeError("房间不存在或已下播")
    room = rooms[0]
    name = (str((room.get("owner") or {}).get("nickname") or "")).strip()[:40]
    status = room.get("status")
    if status == 4:
        return False, name, "主播没在播（已下播）"
    if status != 2:
        return False, name, "直播间当前不可播放（status=%s）" % status
    return True, name, ""

_state_cache = {}
_state_lock = threading.Lock()
STATE_TTL = 30


# 页面存活：关标签页时页面会发 /api/bye，几秒后收摊；心跳只是兜底，断 90 秒才判死。
# 计时用 monotonic，电脑睡眠不计数，醒来不会误杀。
_last_beat = 0.0
_bye_at = 0.0
BEAT_TIMEOUT = 90.0
BYE_GRACE = 6.0

_exiting = threading.Event()


def exit_watchdog():
    while not _exiting.is_set():
        time.sleep(1)
        now = time.monotonic()
        if _bye_at > 0 and now - _bye_at > BYE_GRACE and now - _last_beat > BYE_GRACE:
            log("页面已关闭，退出")
            os._exit(0)
        if _last_beat > 0 and now - _last_beat > BEAT_TIMEOUT:
            log("页面心跳断了 %.0f 秒，退出" % BEAT_TIMEOUT)
            os._exit(0)


def log(msg):
    try:
        print("[主播状态] " + msg, flush=True)
    except Exception:
        pass


def http_get(url, referer="", timeout=10):
    headers = {"User-Agent": UA}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    with OPENER.open(req, timeout=timeout) as resp:
        body = resp.read()
        enc = (resp.headers.get("Content-Encoding") or "").lower()
    if body[:2] == b"\x1f\x8b" or "gzip" in enc:
        try:
            body = gzip.decompress(body)
        except Exception:
            pass
    return body.decode("utf-8", "ignore")


_douyu_real = {}
_douyu_real_lock = threading.Lock()


def douyu_real_rid(rid):
    """斗鱼靓号（vipId）映射到真实 room_id，普通房间原样返回。
    例：82088 是靓号，真实房间 507882，直接拿 82088 查 betard 会返回房间已关闭"""
    rid = str(rid or "").strip()
    if not rid.isdigit():
        return rid
    with _douyu_real_lock:
        hit = _douyu_real.get(rid)
    if hit:
        return hit
    real = rid
    try:
        html = http_get("https://www.douyu.com/" + rid, "https://www.douyu.com/", timeout=8)
        m = re.search(r'room_id\\?":(\d+),\\?"vipId\\?":(\d+)', html)
        if m:
            room_id, vip_id = m.group(1), m.group(2)
            if vip_id == rid and room_id != rid:
                real = room_id
            with _douyu_real_lock:
                _douyu_real[rid] = real
    except Exception:
        pass
    return real


def live_state(platform, rid):
    """返回 {"state": live|replay|off|unknown, "name": 主播名, "error": ""}"""
    key = (platform, rid)
    now = time.time()
    with _state_lock:
        hit = _state_cache.get(key)
    if hit and now - hit[0] < STATE_TTL:
        return hit[1]

    res = {"state": "unknown", "name": "", "error": ""}
    try:
        if platform == "douyu":
            d = json.loads(http_get("https://www.douyu.com/betard/" + douyu_real_rid(rid),
                                    "https://www.douyu.com/"))
            room = d.get("room") or {}
            name = str(room.get("nickname") or "").strip()[:40]
            ss = room.get("show_status")
            loop = room.get("videoLoop")
            if ss == 1:
                st = "replay" if loop == 1 else "live"
            else:
                st = "off"
            res = {"state": st, "name": name, "error": ""}
        elif platform == "huya":
            d = json.loads(http_get(
                "https://mp.huya.com/cache.php?m=Live&do=profileRoom&roomid=" + rid,
                "https://m.huya.com/" + rid))
            data = d.get("data") or {}
            name = str((data.get("profileInfo") or {}).get("nick") or "").strip()[:40]
            ls = str(data.get("liveStatus") or "").upper()
            if ls == "ON":
                st = "live"
            elif ls == "REPLAY":
                st = "replay"
            else:
                st = "off"
            res = {"state": st, "name": name, "error": ""}
        elif platform == "bilibili":
            d = json.loads(http_get(
                "https://api.live.bilibili.com/room/v1/Room/get_info?room_id=" + rid,
                "https://live.bilibili.com/"))
            data = d.get("data") or {}
            ls = data.get("live_status")
            st = "live" if ls == 1 else ("replay" if ls == 2 else "off")
            name = ""
            try:
                a = json.loads(http_get(
                    "https://api.live.bilibili.com/live_user/v1/UserInfo/get_anchor_in_room?roomid=" + rid,
                    "https://live.bilibili.com/"))
                name = str(((a.get("data") or {}).get("info") or {}).get("uname") or "").strip()[:40]
            except Exception:
                pass
            res = {"state": st, "name": name, "error": ""}
        elif platform == "douyin":
            try:
                ok, name, err = _dy_probe(rid)
                res = {"state": "live" if ok else "off", "name": name or "",
                       "error": "" if ok else (err or "")}
            except Exception as e:
                msg = str(e) or type(e).__name__
                # 平台明说"房间不在/已结束"算没开播；风控、网络问题才算查不到
                off_kw = ("房间不存在", "下播", "已结束", "未开播", "暂未开播", "无法查看")
                if any(k in msg for k in off_kw):
                    res = {"state": "off", "name": "", "error": msg[:100]}
                else:
                    res = {"state": "unknown", "name": "", "error": msg[:100]}
        else:
            res = {"state": "unknown", "name": "", "error": "不认识的平台"}
            return res
    except Exception as e:
        res = {"state": "unknown", "name": "", "error": (str(e) or type(e).__name__)[:100]}
        return res

    with _state_lock:
        _state_cache[key] = (now, res)
    return res


def app_dir():
    try:
        if getattr(sys, "frozen", False):
            return os.path.dirname(os.path.abspath(sys.executable))
    except Exception:
        pass
    return os.path.dirname(os.path.abspath(__file__))


def import_channels():
    """读同目录 channels.json —— 多平台分屏会把它关注的主播写在这里"""
    try:
        path = os.path.join(app_dir(), "channels.json")
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return {"ok": False, "channels": [], "error": "没找到 channels.json（先开一次多平台分屏）"}
    out = []
    for c in d.get("channels") or []:
        if not isinstance(c, dict):
            continue
        pf = str(c.get("platform") or "").strip().lower()
        if pf not in ("douyu", "huya", "bilibili", "douyin"):
            continue
        rid = str(c.get("rid") or "").strip()
        if not rid.isdigit():
            continue
        out.append({"platform": pf, "rid": rid, "name": str(c.get("name") or "")[:40]})
    return {"ok": True, "channels": out, "error": ""}


def probe_one(it):
    platform = (it.get("platform") or "").strip().lower()
    rid = (it.get("rid") or "").strip()
    if not rid.isdigit():
        return {"ok": False, "state": "unknown", "name": "", "error": "房间号不对"}
    st = live_state(platform, rid)
    ok = st.get("state") in ("live", "replay")
    return {"ok": ok, "state": st.get("state") or "unknown",
            "name": st.get("name") or "", "error": st.get("error") or ""}


def probe_many(items):
    items = [x for x in (items or []) if isinstance(x, dict)][:200]
    if not items:
        return []
    with ThreadPoolExecutor(max_workers=6) as ex:
        return list(ex.map(probe_one, items))


HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>主播状态</title>
<style>
  *{box-sizing:border-box}
  body{margin:0;background:#f4f6f9;color:#1f2430;
    font:14px/1.55 "Microsoft YaHei","PingFang SC",system-ui,sans-serif}
  .wrap{max-width:1180px;margin:0 auto;padding:20px 18px 32px}
  h1{font-size:18px;margin:0 0 3px;letter-spacing:.02em}
  .sub{font-size:11.5px;color:#8b93a3;margin-bottom:12px}
  .add{display:flex;gap:8px;margin-bottom:10px;max-width:560px}
  select,input,button{font-family:inherit;font-size:13px;border-radius:7px;
    border:1px solid #dbe1ea;background:#fff;color:#1f2430;height:34px;padding:0 10px;outline:none}
  select{padding-right:6px}
  input{flex:1;min-width:0}
  input:focus,select:focus{border-color:#ffb98f;box-shadow:0 0 0 3px #ff7a2f1f}
  button{cursor:pointer;transition:.15s}
  button:hover{border-color:#ffb98f;color:#d9541f}
  #add{background:#ff7a2f;border-color:#ff7a2f;color:#fff;font-weight:600;padding:0 16px}
  #add:hover{background:#f06a1e;color:#fff}
  /* 卡片网格：一屏能塞几十个，不用滚 */
  .list{display:grid;grid-template-columns:repeat(auto-fill,minmax(152px,1fr));gap:7px}
  .card{position:relative;background:#fff;border:1px solid #e6eaf1;border-radius:8px;
    padding:7px 8px 6px 11px;cursor:pointer;transition:.14s;overflow:hidden;min-width:0}
  .card::before{content:"";position:absolute;left:0;top:0;bottom:0;width:3px;background:#d3d9e3}
  .card.live::before{background:#2fb36a}
  .card.replay::before{background:#e8930c}
  .card.err::before{background:#e0564b}
  .card:hover{border-color:#ffb98f;box-shadow:0 3px 12px #ff7a2f14}
  .card .n{font-size:12.5px;font-weight:600;white-space:nowrap;overflow:hidden;
    text-overflow:ellipsis;padding-right:15px;line-height:1.45}
  .card .s{font-size:10.5px;color:#9aa2b1;white-space:nowrap;overflow:hidden;
    text-overflow:ellipsis;margin-top:1px}
  .card .st{font-size:10.5px;color:#a2a9b7;margin-top:3px}
  .card.live .st{color:#2f9e60;font-weight:600}
  .card.replay .st{color:#c98206;font-weight:600}
  .card.err .st{color:#d9534a}
  .card .del{position:absolute;right:2px;top:2px;width:17px;height:17px;padding:0;border:none;
    background:transparent;color:#cfd4de;font-size:13px;line-height:1;border-radius:4px;
    opacity:0;transition:.14s}
  .card:hover .del{opacity:1}
  .card .del:hover{color:#d9534a;background:#fff2f0}
  .del:hover{color:#d9534a}
  .empty{padding:34px 10px;text-align:center;color:#a2a9b7;font-size:12.5px;line-height:1.9;
    border:1px dashed #dde3ec;border-radius:10px;background:#ffffff80}
  .bar{display:flex;align-items:center;gap:12px;margin-top:14px;flex-wrap:wrap}
  #check{background:#fff;padding:0 14px}
  #quit{background:#fff;padding:0 12px;color:#8b93a5;margin-left:2px}
  #quit:hover{border-color:#f3bcb7;color:#d9534a;background:#fff7f6}
  .bar label{font-size:12px;color:#7d8595;display:flex;align-items:center;gap:5px;cursor:pointer}
  .bar input[type=checkbox]{height:auto;margin:0}
  #ts{font-size:11.5px;color:#a2a9b7;margin-left:auto}
  .foot{margin-top:26px;font-size:11px;color:#aab0bc;line-height:1.9}
  #toast{position:fixed;left:50%;bottom:28px;transform:translate(-50%,14px);background:#1f2430e8;
    color:#fff;font-size:12.5px;padding:8px 16px;border-radius:20px;opacity:0;
    pointer-events:none;transition:.22s;z-index:9}
  #toast.on{opacity:1;transform:translate(-50%,0)}
</style>
</head>
<body>
<div class="wrap">
  <h1>主播状态</h1>
  <div class="sub">看谁在播。单击卡片直接进直播间，状态每 3 分钟自动刷新。</div>

  <div class="add">
    <select id="pf">
      <option value="huya">虎牙</option>
      <option value="douyu">斗鱼</option>
      <option value="bilibili">B站</option>
      <option value="douyin">抖音</option>
    </select>
    <input id="inp" placeholder="房间号，或直接粘直播间链接" autocomplete="off" spellcheck="false">
    <button id="add">添加</button>
  </div>

  <div class="list" id="list"></div>

  <div class="bar">
    <button id="check">检查全部</button>
    <button id="imp" title="把多平台分屏里勾选的频道搬过来">从分屏导入</button>
    <button id="quit" title="关掉后台服务，端口一起释放">退出</button>
    <label><input type="checkbox" id="auto" checked> 自动刷新</label>
    <span id="ts"></span>
  </div>

  <div class="foot">
    状态来自平台公开接口：直播中 / 录播（平台在放录像）/ 未开播。查不到一般是网络或平台限制。<br>
    数据只存在这台电脑的浏览器里。
  </div>
</div>
<div id="toast"></div>

<script>
var KEY = "anchor-status-v1";
var PLAT = {douyu:{n:"斗鱼", u:"https://www.douyu.com/"}, huya:{n:"虎牙", u:"https://www.huya.com/"},
            bilibili:{n:"B站", u:"https://live.bilibili.com/"},
            douyin:{n:"抖音", u:"https://live.douyin.com/"}};
var items = [];

try{ items = JSON.parse(localStorage.getItem(KEY) || "[]") || []; }catch(e){ items = []; }

function save(){
  try{ localStorage.setItem(KEY, JSON.stringify(items)); }catch(e){}
}

function toast(t){
  var el = document.getElementById("toast");
  el.textContent = t;
  el.classList.add("on");
  clearTimeout(toast._t);
  toast._t = setTimeout(function(){ el.classList.remove("on"); }, 1800);
}

// 从粘贴的内容里认出平台和房间号
function parseInput(v, fallback){
  v = (v || "").trim();
  var m;
  if((m = v.match(/live\.douyin\.com\/(\d+)/))) return {platform:"douyin", rid:m[1]};
  if((m = v.match(/live\.bilibili\.com\/(?:h5\/)?(\d+)/))) return {platform:"bilibili", rid:m[1]};
  if((m = v.match(/bilibili\.com\/(\d+)/))) return {platform:"bilibili", rid:m[1]};
  if((m = v.match(/douyu\.com\/(?:room\/)?(\d+)/))) return {platform:"douyu", rid:m[1]};
  if((m = v.match(/huya\.com\/(?:room\/)?(\d+)/))) return {platform:"huya", rid:m[1]};
  if((m = v.match(/^(\d+)$/))) return {platform:fallback, rid:m[1]};
  return {platform:fallback, rid:""};
}

function roomUrl(it){
  if(it.platform === "douyu") return "https://www.douyu.com/" + it.rid;
  if(it.platform === "huya") return "https://www.huya.com/" + it.rid;
  if(it.platform === "bilibili") return "https://live.bilibili.com/" + it.rid;
  if(it.platform === "douyin") return "https://live.douyin.com/" + it.rid;
  return "";
}

function label(st){
  if(st === "live") return "直播中";
  if(st === "replay") return "录播";
  if(st === "off") return "未开播";
  if(st === "unknown") return "查不到";
  return "未检查";
}

function render(){
  var box = document.getElementById("list");
  box.innerHTML = "";
  if(!items.length){
    var e = document.createElement("div");
    e.className = "empty";
    e.innerHTML = "还没有添加。<br>上面选平台、填房间号（或直接粘直播间的链接），点右边的添加按钮。";
    box.appendChild(e);
    return;
  }
  items.forEach(function(it, i){
    var card = document.createElement("div");
    card.className = "card" + (it.state === "live" ? " live" : it.state === "replay" ? " replay" :
                               (it.state === "unknown" ? " err" : ""));
    card.title = (it.name ? it.name + "\n" : "") +
                 (PLAT[it.platform] ? PLAT[it.platform].n : it.platform) + " " + it.rid +
                 "\n" + label(it.state) + (it.error ? "\n" + it.error : "") + "\n单击打开直播间";

    var n = document.createElement("div"); n.className = "n";
    n.textContent = it.name || (PLAT[it.platform] ? PLAT[it.platform].n : it.platform) + " " + it.rid;

    var s = document.createElement("div"); s.className = "s";
    s.textContent = (PLAT[it.platform] ? PLAT[it.platform].n : it.platform) + " " + it.rid;

    var st = document.createElement("div"); st.className = "st";
    st.textContent = label(it.state);

    var del = document.createElement("button");
    del.className = "del"; del.textContent = "×"; del.title = "删除";
    del.addEventListener("click", function(e){
      e.stopPropagation();
      items.splice(i, 1);
      save(); render();
    });

    card.appendChild(n); card.appendChild(s); card.appendChild(st); card.appendChild(del);
    card.addEventListener("click", function(){
      var u = roomUrl(it);
      if(u) window.open(u, "_blank", "noopener");
    });
    box.appendChild(card);
  });
}

function addItem(){
  var inp = document.getElementById("inp");
  var pf = document.getElementById("pf").value;
  var r = parseInput(inp.value, pf);
  if(!r.rid){ toast("房间号没认出来"); inp.focus(); return; }
  if(!PLAT[r.platform]){ toast("这个平台还不支持"); return; }
  var dup = items.some(function(x){ return x.platform === r.platform && x.rid === r.rid; });
  if(dup){ toast("列表里已经有了"); return; }
  items.push({platform:r.platform, rid:r.rid, name:"", state:"", error:""});
  save(); render(); inp.value = "";
  probe();
}

var probing = false;

function probe(){
  if(probing || !items.length) return;
  probing = true;
  var btn = document.getElementById("check");
  btn.disabled = true;
  btn.textContent = "检查中…";
  fetch("/api/probe", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({items: items.map(function(x){
      return {platform:x.platform, rid:x.rid};
    })})
  }).then(function(r){ return r.json(); }).then(function(d){
    var res = d.results || [];
    items.forEach(function(x, i){
      var r = res[i] || {state:"unknown", error:"无结果"};
      x.state = r.state || "unknown";
      x.error = r.error || "";
      if(r.name) x.name = r.name;
    });
    save(); render();
    var n = items.filter(function(x){ return x.state === "live"; }).length;
    var m = items.filter(function(x){ return x.state === "replay"; }).length;
    document.getElementById("ts").textContent =
      "上次检查 " + new Date().toLocaleTimeString("zh-CN", {hour:"2-digit", minute:"2-digit"}) +
      " · " + n + " 在播" + (m ? "，" + m + " 录播" : "");
  }).catch(function(){
    toast("检查失败，服务可能没在跑");
  }).finally(function(){
    probing = false;
    btn.disabled = false;
    btn.textContent = "检查全部";
  });
}

var timer = null;
function syncAuto(){
  if(timer){ clearInterval(timer); timer = null; }
  if(document.getElementById("auto").checked){
    timer = setInterval(probe, 180000);
  }
}

document.getElementById("add").addEventListener("click", addItem);
document.getElementById("inp").addEventListener("keydown", function(e){
  if(e.key === "Enter") addItem();
});
document.getElementById("check").addEventListener("click", probe);

document.getElementById("quit").addEventListener("click", function(){
  fetch("/api/quit", {method:"POST"}).catch(function(){});
  setTimeout(function(){
    document.body.innerHTML =
      '<div style="display:flex;height:78vh;align-items:center;justify-content:center;' +
      'font:14px/1.8 system-ui,sans-serif;color:#8b93a3;text-align:center">' +
      '已退出，后台服务停了<br>这个页面可以关掉</div>';
  }, 350);
});

document.getElementById("imp").addEventListener("click", function(){
  var btn = document.getElementById("imp");
  btn.disabled = true;
  fetch("/api/import").then(function(r){ return r.json(); }).then(function(d){
    if(!d.ok){ toast(d.error || "导入失败"); return; }
    var added = 0;
    (d.channels || []).forEach(function(c){
      var dup = items.some(function(x){ return x.platform === c.platform && x.rid === c.rid; });
      if(dup) return;
      items.push({platform:c.platform, rid:c.rid, name:c.name || "", state:"", error:""});
      added++;
    });
    save(); render();
    toast(added ? ("导入了 " + added + " 个主播") : "分屏里的都已经在这了");
    if(added) probe();
  }).catch(function(){
    toast("导入失败");
  }).finally(function(){
    btn.disabled = false;
  });
});
document.getElementById("auto").addEventListener("change", syncAuto);

function beatAlive(){
  try{ fetch("/api/alive", {cache:"no-store"}).catch(function(){}); }catch(e){}
}
beatAlive();
setInterval(beatAlive, 4000);
window.addEventListener("pagehide", function(){
  try{ if(navigator.sendBeacon) navigator.sendBeacon("/api/bye", ""); }catch(e){}
});

render();
syncAuto();
setTimeout(probe, 300);
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "AnchorStatus/1.0"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="text/plain; charset=utf-8"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass

    def do_GET(self):
        u = urlparse(self.path)
        if u.path in ("/", "/index.html"):
            self._send(200, HTML, "text/html; charset=utf-8")
            return
        global _last_beat, _bye_at
        if u.path == "/api/ping":
            self._send(200, "ok")
            return
        if u.path == "/api/alive":
            _last_beat = time.monotonic()
            _bye_at = 0.0
            self._send(200, "ok")
            return
        if u.path == "/api/bye":
            _bye_at = time.monotonic()
            self._send(200, "ok")
            return
        if u.path == "/api/import":
            self._send(200, json.dumps(import_channels(), ensure_ascii=False),
                       "application/json; charset=utf-8")
            return
        if u.path == "/favicon.ico":
            self._send(204, b"")
            return
        self._send(404, "not found")

    def do_POST(self):
        global _bye_at
        u = urlparse(self.path)
        if u.path == "/api/bye":
            _bye_at = time.monotonic()
            self._send(200, "ok")
            return
        if u.path == "/api/quit":
            self._send(200, "ok")
            threading.Timer(0.3, lambda: os._exit(0)).start()
            return
        if u.path != "/api/probe":
            self._send(404, "not found")
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            body = json.loads(raw.decode("utf-8", "ignore") or "{}")
            results = probe_many(body.get("items"))
            self._send(200, json.dumps({"results": results}, ensure_ascii=False),
                       "application/json; charset=utf-8")
        except Exception as e:
            self._send(500, json.dumps({"error": str(e)[:120]}, ensure_ascii=False),
                       "application/json; charset=utf-8")


def already_running(port):
    try:
        req = urllib.request.Request("http://127.0.0.1:%d/api/ping" % port,
                                     headers={"User-Agent": UA})
        with OPENER.open(req, timeout=1.2) as resp:
            return resp.read().strip() == b"ok"
    except Exception:
        return False


def main():
    srv = None
    port = 0
    for p in range(PORT_BASE, PORT_MAX + 1):
        if already_running(p):
            log("已经在跑了：http://127.0.0.1:%d/" % p)
            if not os.environ.get("NO_BROWSER"):
                webbrowser.open("http://127.0.0.1:%d/" % p)
            return
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", p), Handler)
            port = p
            break
        except OSError:
            continue
    if srv is None:
        log("%d-%d 端口都被占了，换个时间再试" % (PORT_BASE, PORT_MAX))
        return
    url = "http://127.0.0.1:%d/" % port
    log("已启动：" + url)
    threading.Thread(target=exit_watchdog, daemon=True).start()
    if not os.environ.get("NO_BROWSER"):
        threading.Timer(0.7, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
