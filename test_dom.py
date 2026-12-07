import time
from playwright.sync_api import sync_playwright

def diagnose():
    with sync_playwright() as p:
        # 复用之前的登录数据目录
        context = p.chromium.launch_persistent_context(
            user_data_dir="./meituan_profile",
            headless=False
        )
        page = context.pages[0] if context.pages else context.new_page()
        page.goto("https://minsu.dianping.com/", wait_until="domcontentloaded")
        time.sleep(8) # 等待登录态与页面加载

        print("\n=== 1. 检查 iframe ===")
        frames = page.frames
        print(f"共发现 {len(frames)} 个 frame")
        for idx, frame in enumerate(frames):
            print(f"frame[{idx}]: {frame.url}")

        print("\n=== 2. 在页面中搜索带有 '¥' 的元素 ===")
        # 在当前页所有 frame 中寻找包含 ¥ 的元素
        for frame in page.frames:
            try:
                elements = frame.locator("*:has-text('¥')").all()
                if elements:
                    print(f"在 {frame.url} 找到 {len(elements)} 个含 '¥' 元素")
                    # 输出第一个元素的结构
                    if len(elements) > 0:
                        html = elements[0].evaluate("el => el.outerHTML")
                        print(f"示例元素 HTML (前500字符):\n{html[:500]}")
            except Exception:
                pass

        print("\n=== 3. 尝试打印所有 class 名称 ===")
        classes = page.evaluate("""
            () => {
                const els = document.querySelectorAll('div, li, article');
                const cls = new Set();
                els.forEach(el => {
                    if (el.className && typeof el.className === 'string') {
                        el.className.split(' ').forEach(c => {
                            if (c && c.length < 30) cls.add(c);
                        });
                    }
                });
                return Array.from(cls).slice(0, 50);
            }
        """)
        print("页面常见 class:", classes)

        context.close()

if __name__ == "__main__":
    diagnose()