"""Headless desktop UI checks using synthetic courses and an isolated bridge."""
import json
import sys

from playwright.sync_api import expect, sync_playwright

from check_teams_and_schedule import mock_app
from check_grade_view import fixture


def check(browser):
    page = browser.new_page(viewport={"width": 470, "height": 755})
    page.set_default_timeout(5000)
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    data = fixture(["A", "B"])
    page.add_init_script("""
        localStorage.setItem('mb.tour.done','1');
        window.payload = """ + json.dumps(data) + """;
        window.opened = [];
        window.saved = [];
        window.batch = [];
        window.pywebview = {api:{
            get_data: async () => window.payload,
            setup_status: async () => ({need_setup:false, grade_mode:'letters'}),
            autostart_status: async () => ({supported:true, installed:false}),
            browser_get: async () => ({ok:true, installed:[]}),
            open_folder: async path => { opened.push(path); return {ok:true}; },
            files_download: async it => { saved.push(it); return {ok:true}; },
            files_download_all: async (...args) => { batch.push(args); return {ok:true}; },
            files_list: async (cid, fid) => {
                const root = {name:'Root', folderId:''};
                const unit = {kind:'folder', name:'Unit 4', folderId:'222'};
                const classes = {kind:'folder', name:'Classes', folderId:'111'};
                const item = {kind:'file', name:'sample.pdf', url:'https://example.test/sample.pdf'};
                const folders = fid === '' ? [classes] : fid === '111' ? [unit] : [];
                const files = fid === '222' ? [item] : [];
                const breadcrumb = fid === '222' ? [root, classes] : [root];
                return {ok:true, folders, files, items:[...folders,...files], breadcrumb};
            }
        }};
    """)
    mock_app(page)
    query = page.locator

    def activate(selector):
        expect(query(selector)).to_be_visible()
        query(selector).evaluate("el => el.click()")

    def theme(name):
        dark = name == "dark"
        expect(query("#setDarkMode")).to_have_attribute("aria-checked", str(dark).lower())
        expect(query("#setDarkStatus")).to_have_text("已开启" if dark else "已关闭")
        expect(query("html")).to_have_attribute("data-dark", "1" if dark else "0")
        expect(query("#setTheme [aria-pressed=true]")).to_have_attribute("data-th", name)

    def colors(bg, fg):
        for sel, value in [("#setBg", bg), ("#setFg", fg)]:
            query(sel).evaluate("""(el, color) => {
                el.value = color;
                el.dispatchEvent(new Event('input'));
                el.dispatchEvent(new Event('change'));
            }""", value)

    def verify_colors(bg, fg):
        assert page.evaluate("""() => [localStorage.getItem('mb.bg'), localStorage.getItem('mb.fg'),
            document.querySelector('#setBg').value, document.querySelector('#setFg').value,
            document.documentElement.style.getPropertyValue('--bgColor'),
            document.documentElement.style.getPropertyValue('--text')]""") == [bg, fg] * 3

    activate("#btnSettings")
    theme("warm")
    expect(query("#setTheme button")).to_have_text(["浅绿", "米白", "冷灰", "浅蓝", "藕粉", "深色"])
    expect(query("#setup")).to_contain_text("ManageBac 资料")
    expect(query("#setpanel .download-location")).to_contain_text("桌面 / ManageBac 资料")
    activate("#setpanel .download-location")
    assert page.evaluate("opened") == [""]
    activate("#setTheme [data-th=blue]")
    colors("#e7f6fd", "#1b2941")
    verify_colors("#e7f6fd", "#1b2941")
    query("#setDarkMode").press("Space")
    theme("dark")
    assert page.evaluate("!localStorage.getItem('mb.bg') && !localStorage.getItem('mb.fg')")
    colors("#1c2430", "#e5effa")
    page.reload()
    activate("#btnSettings")
    theme("dark")
    verify_colors("#1c2430", "#e5effa")
    activate("#setDarkMode")
    theme("blue")
    verify_colors("#e7f6fd", "#1b2941")
    activate("#setDarkMode")
    theme("dark")
    verify_colors("#1c2430", "#e5effa")

    for w, h in ((320, 395), (470, 755), (1120, 780)):
        page.set_viewport_size({"width": w, "height": h})
        page.evaluate("document.querySelector('#setpanel .clbody').scrollTop = 600")
        activate("#setClose")
        activate("#btnSettings")
        expect(query("#setDarkMode")).to_be_in_viewport(ratio=1)
        expect(query("#setTheme")).to_be_in_viewport(ratio=1)
        assert page.evaluate("""() => {
            const body = document.querySelector('#setpanel .clbody');
            return body.scrollTop === 0 && body.firstElementChild.id === 'setDarkMode' &&
                [...body.querySelectorAll('#setDarkMode,#setTheme button,.download-location')]
                    .every(el => el.scrollWidth <= el.clientWidth + 1);
        }""")
    activate("#setTheme [data-th=green]")
    theme("green")
    activate("#setTheme [data-th=dark]")
    theme("dark")
    activate("#setDarkMode")
    theme("green")
    activate("#setClose")
    print("PASS dark switch, six presets, persisted colors, keyboard and three sizes")

    page.evaluate("() => { window.updateData(payload); switchTab(3, false); }")
    activate("#page-files .download-location")
    assert page.evaluate("opened") == [""]
    activate("#files-content .frow.isdir")
    expect(query("#files-content .frow.isdir")).to_contain_text("Unit 4")
    activate("#files-content .frow.isdir")
    expect(query(".fpath .fcur")).to_have_text("Unit 4")
    activate("#files-content .frow:not(.isdir)")
    activate("#fdlall")
    assert page.evaluate("saved[0].subDir") == "Classes/Unit 4"
    assert page.evaluate("saved[0].className") == "Subject 1"
    assert page.evaluate("batch") == [["1", "222", "Subject 1", "Classes/Unit 4"]]
    assert page.evaluate("""() => {
        const root = {folderId:'', name:'Root'};
        const classes = {folderId:'111', name:'Classes'};
        const current = {folderId:'222', name:'Unit 4'};
        return [[], [root], [root,classes], [root,classes,current],
            [root,classes,{...current,folderId:''}]].every(bc =>
                filesTrail(bc).map(c=>c.name).join('/') === 'Classes/Unit 4');
    }""")
    page.set_viewport_size({"width": 320, "height": 395})
    path = r"C:\Desktop\ManageBac 资料\Subject 1\Classes\Unit 4"
    page.evaluate("p => window.downloadDone(1,1,'a'.repeat(200)+'.pdf',p)", path)
    expect(query("#toastOpen")).to_have_attribute("title", path)
    expect(query("#toastOpen")).to_be_in_viewport(ratio=1)
    expect(query("#toast")).to_be_in_viewport(ratio=1)
    expect(query("#toast small")).to_have_text("ManageBac 资料 / … / Unit 4")
    assert query("#toast").bounding_box()["height"] < 100
    activate("#toastOpen")
    assert page.evaluate("opened") == ["", path]
    activate("#fback")
    expect(query(".fpath .fcur")).to_have_text("Classes")

    page.evaluate("""() => {
        const api = pywebview.api;
        const list = api.files_list;
        api.files_list = () => new Promise(resolve => {window.oldResponse = resolve;});
        filesLoad('222', true, 'Unit 4');
        api.files_list = list;
    }""")
    query("#fsel").select_option("2")
    expect(query("#files-content .frow.isdir")).to_contain_text("Classes")
    page.evaluate("""() => oldResponse({ok:true, files:[], folders:[], items:[], breadcrumb:[]})""")
    expect(query("#files-content .frow.isdir")).to_contain_text("Classes")
    assert page.evaluate("FSTATE.cid === '2' && filesSubdir() === ''")
    page.evaluate("""() => {
        pywebview.api.files_list = async () => ({ok:false,error:'offline'});
        filesLoad('', true);
    }""")
    expect(query("#files-content")).to_contain_text("offline")
    activate("#page-files .download-location")
    assert page.evaluate("opened") == ["", path, ""]
    page.evaluate("pywebview.api.open_folder = async () => ({ok:false,error:'文件夹已移动'})")
    activate("#page-files .download-location")
    expect(query("#toast")).to_contain_text("文件夹已移动")
    print("PASS folder buttons, completion, single/batch destinations, navigation and stale replies")

    page.evaluate("""() => {
        localStorage.removeItem('mb.theme.other');
        localStorage.setItem('mb.theme','dark');
    }""")
    page.reload()
    activate("#btnSettings")
    theme("dark")
    activate("#setDarkMode")
    theme("warm")
    assert not errors, errors
    page.close()
    print("PASS existing dark preference without previous light theme")


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=sys.argv[1],
                                     args=["--disable-background-networking", "--disable-sync"])
        check(browser)
        browser.close()
