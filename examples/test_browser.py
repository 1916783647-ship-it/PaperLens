"""Offline Chromium interaction test. Requires websocket-client and a local Chrome/Edge binary."""

import argparse
import base64
import json
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.request import urlopen

import websocket


def port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def until(fn, seconds=75):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            value = fn()
            if value:
                return value
        except (ConnectionError, OSError):
            pass
        time.sleep(0.15)
    raise TimeoutError("Browser step did not complete")


def run(exe, root, screenshots=None):
    web = port()
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    import threading

    import uvicorn

    from examples.offline_platform import fixture, offline_app

    work = root / "data"
    work.mkdir()
    fixture(work / "teaching-example.pdf")
    server = uvicorn.Server(
        uvicorn.Config(offline_app(work), host="127.0.0.1", port=web, access_log=False)
    )
    serving = threading.Thread(target=server.run)
    serving.start()
    browser = None
    steps = []
    try:
        url = f"http://127.0.0.1:{web}"
        until(lambda: urlopen(url + "/api/config", timeout=2).status == 200)
        profile = root / "browser"
        browser = subprocess.Popen(
            [
                exe,
                "--headless=new",
                "--disable-background-networking",
                "--disable-sync",
                "--no-first-run",
                "--no-default-browser-check",
                "--remote-debugging-port=0",
                "--user-data-dir=" + str(profile),
                "about:blank",
            ],
            creationflags=flags,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        active = profile / "DevToolsActivePort"
        debug = until(lambda: active.read_text().splitlines()[0] if active.is_file() else None)
        tab = next(
            t
            for t in json.load(urlopen("http://127.0.0.1:" + debug + "/json/list"))
            if t["type"] == "page"
        )
        ws = websocket.create_connection(tab["webSocketDebuggerUrl"], suppress_origin=True, timeout=15)
        seq = 0

        def cdp(method, params=None):
            nonlocal seq
            seq += 1
            call = seq
            ws.send(json.dumps(dict(id=seq, method=method, params=params or {})))
            while True:
                event = json.loads(ws.recv())
                if event.get("method") == "Page.javascriptDialogOpening":
                    seq += 1
                    ws.send(
                        json.dumps(
                            dict(id=seq, method="Page.handleJavaScriptDialog", params={"accept": True})
                        )
                    )
                if event.get("id") == call:
                    if "error" in event:
                        raise RuntimeError(event["error"])
                    return event["result"]

        def js(code):
            r = cdp("Runtime.evaluate", dict(expression=code, returnByValue=True, awaitPromise=True))
            if "exceptionDetails" in r:
                raise RuntimeError(r["exceptionDetails"]["text"] + " " + code[:100])
            return r["result"].get("value")

        def click(selector):
            js("document.querySelector(" + json.dumps(selector) + ").click()")

        def check(label, expr):
            try:
                until(lambda: js(expr))
            except TimeoutError:
                raise AssertionError(
                    label
                    + " | "
                    + str(
                        js(
                            "document.querySelector('#notice')?.innerText+' '+document.querySelector('#analysis-panel')?.innerText?.slice(0,800)"
                        )
                    )
                ) from None
            steps.append(label)

        def shot(name):
            if screenshots:
                screenshots.mkdir(exist_ok=True, parents=True)
                image = cdp("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": False})
                (screenshots / (name + ".png")).write_bytes(base64.b64decode(image["data"]))

        cdp(
            "Emulation.setDeviceMetricsOverride",
            dict(width=1440, height=1000, deviceScaleFactor=1, mobile=False),
        )
        cdp("Page.setDownloadBehavior", {"behavior": "allow", "downloadPath": str(root)})
        cdp("Page.enable")
        cdp("Page.navigate", {"url": url})
        check(
            "准备页已加载",
            "document.querySelector('#pdf-file') && typeof state!=='undefined' && !!state.token",
        )
        shot("01-prepare")
        doc = cdp("DOM.getDocument")["root"]["nodeId"]
        node = cdp("DOM.querySelector", {"nodeId": doc, "selector": "#pdf-file"})["nodeId"]
        cdp(
            "DOM.setFileInputFiles", {"nodeId": node, "files": [str(root / "data/teaching-example.pdf")]}
        )
        until(lambda: js("!!state.file && !document.querySelector('#parse-button').disabled"))
        click("#parse-button")
        check("上传并解析双页 PDF", "state.bundle?.page_count===2")
        js("document.querySelector('#actor').value='UI fixture'")
        click("#acknowledged")
        click("#confirm-button")
        check("确认修订", "state.bundle?.confirmed && state.bundle.bundle_revision===2")
        click("#open-analysis")
        check(
            "工作台可启动检测",
            "!document.querySelector('#analysis-panel').hidden && document.querySelector('#analysis-panel [role=status]')?.textContent.includes('尚无')",
        )
        click("#start-analysis")
        check(
            "两分支返回并区分待核与图像候选",
            "document.querySelectorAll('.analysis-item').length>=4 && document.querySelectorAll('.review-choice input').length===2",
        )
        check("详情默认折叠", "![...document.querySelectorAll('.result-row')].some(n=>n.open)")
        js("window.scrollTo(0,0)")
        shot("02-report")
        number = "[...document.querySelectorAll('.result-row')].find(x=>x.textContent.includes('obtains 92.5'))"
        js(number + ".querySelector('summary').click()")
        check(
            "普通详情保留完整英文一次，中文说明与定位可见",
            number
            + ".innerText.split('Model A obtains 92.5% accuracy on the test split.').length===2 && "
            + number
            + ".innerText.includes('原表显示 92.5%，原文报告 92.5%。') && "
            + number
            + ".innerText.includes('查看论文原文') && !"
            + number
            + ".querySelector('.report-evidence').open",
        )
        js(number + ".querySelector('.report-evidence summary').click()")
        check(
            "展开后保留英文、原表数值和计算依据",
            number
            + ".querySelector('.report-evidence').open && "
            + number
            + ".innerText.includes('92.5%')",
        )
        js(number + ".scrollIntoView()")
        shot("03-evidence")
        js(number + ".querySelector('.report-evidence summary').click()")
        check(
            "数值依据可单独收起",
            number + ".open && !" + number + ".querySelector('.report-evidence').open",
        )
        js(number + ".querySelector('summary').click()")
        check("详情可以收起", "!" + number + ".open")
        click(".review-box>summary")
        js(
            "[...document.querySelectorAll('.review-box button')].find(x=>x.textContent==='全选待核').click()"
        )
        check("全选仅包含两条待核", "document.querySelectorAll('.review-choice :checked').length===2")
        js(
            "[...document.querySelectorAll('.review-box button')].find(x=>x.textContent==='取消选择').click()"
        )
        check("取消选择保留初检", "!document.querySelectorAll('.review-choice :checked').length")
        js(
            "[...document.querySelectorAll('.review-choice')].find(x=>x.textContent.includes('Model A has')).querySelector('input').click()"
        )
        js(
            "[...document.querySelectorAll('.review-box button')].find(x=>x.textContent==='审核选中项').click()"
        )
        check(
            "选审后报告自动更新",
            "document.querySelectorAll('.review-choice input').length===1 && document.querySelector('#analysis-panel [role=status]').textContent.includes('二次审核已完成')",
        )
        check(
            "可读导出始终可见，JSON 折叠于高级操作",
            "!document.querySelector('.report-advanced').open && document.querySelector('#export-readable').checkVisibility() && !document.querySelector('.report-advanced a').checkVisibility()",
        )
        click(".report-advanced summary")
        check(
            "高级操作可显示 JSON 下载",
            "document.querySelector('.report-advanced a[download]').checkVisibility()",
        )
        check(
            "JSON 导出仍包含图像及已选审核",
            "fetch(document.querySelector('#analysis-panel a[download]').href).then(r=>r.json()).then(r=>r.findings.some(f=>f.image_decision)&&r.findings.some(f=>f.review?.reviewed_verdict==='supported'))",
        )
        js(
            "const ff=document.querySelector('.report-list-head select');ff.value='image';ff.dispatchEvent(new Event('change'))"
        )
        click(".result-row summary")
        check(
            "普通图像详情显示原图和人工状态，算法依据仍收起",
            "document.querySelector('.report-previews img')?.naturalWidth>0 && !document.querySelector('.report-evidence').open && document.querySelector('.result-body').innerText.includes('人工复核状态') && !document.querySelector('.result-body').innerText.includes('算法匹配分值')",
        )
        click(".result-row .report-evidence summary")
        check(
            "图像候选含原图与区域",
            "document.querySelector('.report-image-pair img')?.naturalWidth>0 && !!document.querySelector('.report-image-pair .image-match-box')",
        )
        js("document.querySelector('.result-row').scrollIntoView()")
        shot("04-images")
        click(".result-row .report-evidence summary")
        check(
            "收起图像对照后原图仍可见",
            "!document.querySelector('.report-evidence').open && document.querySelector('.report-previews img').checkVisibility()",
        )
        click("#export-readable")
        file = until(lambda: next(root.glob("*-检测报告.html"), None))
        saved = file.read_text(encoding="utf8")
        assert (
            "Model B shows" in saved
            and "92.5%" in saved
            and "data:image/" in saved
            and "#page=" in saved
        )
        if screenshots:
            (screenshots / "示例检测报告.html").write_text(saved, encoding="utf8")
        steps.append("筛选图像时导出的可读报告仍包含全部结果和内嵌图片")
        click(".result-row .report-evidence summary")
        click(".result-body button")
        check(
            "图像复核复用已保存候选",
            "document.querySelector('#image-checks-panel').open && document.querySelector('#image-checks-result img')?.naturalWidth>0",
        )
        js(
            "window.externalAttempts=0;window.previewAttempts=0;const savedFetch=window.fetch;window.fetch=(u,...a)=>{if(String(u).endsWith('/image-model-preview'))window.previewAttempts++;if(/image-model-reviews|image-context-reviews|image-batches$/.test(String(u))&&a[0]?.method==='POST'){externalAttempts++;throw Error('external call prohibited');}return savedFetch(u,...a);}"
        )
        js(
            "[...document.querySelectorAll('#image-checks-result button')].find(x=>x.textContent==='发送此候选进行模型审核').click()"
        )
        check(
            "发送前预览实际图片",
            "!!document.querySelector('.vision-consent[open] img')?.naturalWidth && !document.querySelector('.vision-consent footer .primary').disabled",
        )
        shot("05-consent")
        click(".vision-consent footer .secondary")
        check(
            "取消预览无模型调用",
            "!document.querySelector('.vision-consent') && !externalAttempts && previewAttempts===1",
        )
        js(
            "const pick=document.querySelector('.image-match input[type=checkbox]');pick.click();[...document.querySelectorAll('#image-checks-result button')].find(b=>b.textContent==='开始审核勾选项').click()"
        )
        check("批量发送同样预览", "!!document.querySelector('.vision-consent[open] img')?.naturalWidth")
        click(".vision-consent footer .secondary")
        check("取消批量无模型调用", "!externalAttempts && previewAttempts===2")
        js(
            "const form=document.querySelector('.image-match form');form.querySelector('select').value='uncertain';form.querySelector('input').value='演示复核人';form.querySelector('textarea').value='保留此对照，回看论文图注。';form.dispatchEvent(new Event('input'));form.requestSubmit()"
        )
        check(
            "人工意见保存后统一报告同步",
            "document.querySelector('.result-row .result-body').textContent.includes('人工暂无法确定')",
        )
        js(
            "document.querySelector('#image-checks-panel').open=false;ff.value='all';ff.dispatchEvent(new Event('change'))"
        )
        js(number + ".open=true;" + number + ".querySelector('.evidence-locations a').click()")
        check(
            "定位原页和原格矩形",
            "state.page===1 && !document.querySelector('#workspace').classList.contains('report-mode') && !!document.querySelector('#page-overlay .cell')",
        )
        click("#open-analysis")
        check("从原文返回报告", "document.querySelector('#workspace').classList.contains('report-mode')")
        report_url = js("document.querySelector('#analysis-panel a[download]').href")
        requests_before = json.load(urlopen(report_url))["model_request_count"]
        js("window.__paperlensPreviousPage=true")
        cdp("Page.reload")
        check(
            "刷新自动恢复报告与选审结果",
            "!window.__paperlensPreviousPage && document.querySelectorAll('.review-choice input').length===1 && document.querySelectorAll('.result-row').length>=4 && !document.querySelector('#analysis-panel').hidden",
        )
        assert json.load(urlopen(report_url))["model_request_count"] == requests_before
        steps.append("刷新与恢复未重复执行模拟模型请求")
        check(
            "筛选长陈述完整可展开",
            "(()=>{const t='Long English claim '.repeat(50);const e=ReportView.detail({id:'fixture',kind:'numeric',status:'technical',title:t,locations:[],facts:[],excerpts:[],issues:[],tables:[]},{});return e.querySelector('.result-title').textContent===t && e.textContent.split(t).length===2 && e.querySelector('.report-badge').textContent==='检测未完成'})()",
        )
        check(
            "缺失依据及非法理由安全展示，四种数值状态清晰",
            "['supported','refuted','undetermined','technical'].every((status,i)=>{const e=ReportView.detail({kind:'numeric',status,title:'Original.',explanation:JSON.stringify({verdict:'secret'}),reason:'Traceback (most recent call last): unexpected',excerpts:[{text:'Original.'}]},{});return e.querySelector('.report-badge').textContent===['支持','异常','待核','检测未完成'][i] && e.textContent.includes('未提供完整') && !e.textContent.includes('secret') && !e.textContent.includes('Traceback') && e.textContent.includes('缺少页码') && e.textContent.split('Original.').length===2})",
        )
        ws.close()
        return steps
    finally:
        if browser:
            browser.terminate()
            try:
                browser.wait(timeout=7)
            except subprocess.TimeoutExpired:
                browser.kill()
                browser.wait()
        server.should_exit = True
        serving.join(30)
        if serving.is_alive():
            raise RuntimeError("Offline server did not stop")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--browser", required=True)
    p.add_argument("--record", type=Path)
    p.add_argument("--screenshots", type=Path)
    a = p.parse_args()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        result = {
            "mode": "offline_browser_fixture",
            "real_model_requests": 0,
            "steps": run(a.browser, Path(d), a.screenshots),
        }
    if a.record:
        a.record.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8")
    print(json.dumps(result, ensure_ascii=False))
