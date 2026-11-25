"""把已生成的 HTML 测试报告导出为 PDF。

实现方式：调用系统已安装的 Edge / Chrome 无头模式打印为 PDF，不依赖额外 Python 库。
报告页面在 `?export=1` 模式下会关闭图表懒渲染与动画，保证 PDF 里每张图都是完整的。

PDF 在生成报告时一并产出，页面上的按钮只是指向已生成文件的下载链接，
因此不需要任何服务常驻。
"""

import glob
import os
import shutil
import subprocess
import tempfile
import threading
import time

# 常见浏览器安装位置（Edge 优先，Windows 自带概率最高）
BROWSER_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
]

# 同一时刻只允许一个导出任务，避免并发拉起多个浏览器
_EXPORT_LOCK = threading.Lock()


def find_browser(explicit=None):
    """定位可用的 Chromium 内核浏览器，返回可执行文件路径或 None"""
    if explicit and os.path.exists(explicit):
        return explicit
    for path in BROWSER_CANDIDATES:
        if os.path.exists(path):
            return path
    return None


def _target_locked(dst):
    """目标 PDF 是否被其他程序占用（如 PDF 阅读器正打开着上一轮报告）"""
    if not os.path.exists(dst):
        return False
    try:
        with open(dst, "r+b"):
            pass
        return False
    except PermissionError:
        return True


def _move_into(src, dst):
    """同盘原子改名落位，跨盘则复制后删除临时文件"""
    if os.path.splitdrive(src)[0].lower() == os.path.splitdrive(dst)[0].lower():
        os.replace(src, dst)
    else:
        shutil.copy2(src, dst)
        os.remove(src)


def _place_pdf(src, dst, tries=10, delay=1.0):
    """把打印产物落位到正式路径，返回 (实际落位路径, 是否使用了备用名)。

    目标 PDF 被阅读器等程序占用时，等待重试没有意义，直接改用带时间戳的
    备用文件名（如 192.168.80.116_20261022-2305.pdf）保存，保证本轮产物
    不丢失；源文件可能仍被浏览器进程短暂持有，这种情况才需要短重试。
    """
    for _ in range(tries):
        try:
            if not _target_locked(dst):
                _move_into(src, dst)
                return dst, False
            break  # 目标被占用，重试无意义，直接走备用名
        except PermissionError:
            time.sleep(delay)
        except OSError as e:
            if getattr(e, "winerror", None) != 17:  # 17=跨盘移动不支持
                raise
            try:
                shutil.copy2(src, dst)
                os.remove(src)
                return dst, False
            except PermissionError:
                time.sleep(delay)

    base, ext = os.path.splitext(dst)
    alt = f"{base}_{time.strftime('%Y%m%d-%H%M%S')}{ext}"
    for _ in range(tries):
        try:
            _move_into(src, alt)
            return alt, True
        except PermissionError:
            time.sleep(delay)
    raise PermissionError(f"{dst} 与备用路径均被锁定")


def export_pdf(url, pdf_path, browser, timeout=300, attempts=3):
    """把指定 URL 打印成 PDF，返回 (是否成功, 实际落位路径或 None, 提示信息)

    无头浏览器先打印到系统临时目录，确认本次确实生成了新文件后再落位到正式
    路径，避免把上一次遗留的旧 PDF 误当成导出成功；正式路径被 PDF 阅读器等
    程序占用时自动改用带时间戳的备用文件名，保证产物不丢。
    """
    if not browser:
        return False, None, "未找到 Edge / Chrome，无法导出 PDF"

    out_dir = os.path.dirname(os.path.abspath(pdf_path))
    os.makedirs(out_dir, exist_ok=True)
    url += "&retry=" if "?" in url else "?retry="

    last_hint = "未知原因"
    for i in range(attempts):
        fd, part_path = tempfile.mkstemp(prefix="report_pdf_", suffix=".part")
        os.close(fd)
        profile_dir = tempfile.mkdtemp(prefix="report_pdf_")
        cmd = [
            browser,
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            f"--user-data-dir={profile_dir}",
            "--no-pdf-header-footer",
            "--run-all-compositor-stages-before-draw",
            # 不加 --virtual-time-budget：导出模式的图表在页面解析时同步渲染完成，
            # 该参数会让浏览器进程挂住约 60 秒并一直持有输出文件句柄，
            # 导致后续改名/移动报"拒绝访问"
            f"--print-to-pdf={part_path}",
            f"{url}{i}",
        ]
        try:
            with _EXPORT_LOCK:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            if os.path.exists(part_path) and os.path.getsize(part_path) >= 10240:
                size = os.path.getsize(part_path)
                try:
                    placed, used_alt = _place_pdf(part_path, pdf_path)
                except PermissionError:
                    last_hint = "PDF 已生成但正式与备用路径均被长期锁定"
                else:
                    note = ""
                    if used_alt:
                        note = f"，原文件被占用已改存为 {os.path.basename(placed)}"
                        _cleanup_stale_alts(pdf_path, placed)
                    return True, placed, f"{size / 1024 / 1024:.1f} MB{note}"
            elif os.path.exists(part_path):
                last_hint = f"PDF 异常偏小（{os.path.getsize(part_path)} 字节）"
            else:
                err = (proc.stderr or "").strip().splitlines()
                last_hint = f"未生成 PDF（{err[-1] if err else f'退出码 {proc.returncode}'}）"
        except subprocess.TimeoutExpired:
            last_hint = f"导出超时（>{timeout} 秒）"
        except Exception as e:
            last_hint = f"导出异常：{e}"
        finally:
            shutil.rmtree(profile_dir, ignore_errors=True)
            if os.path.exists(part_path):
                try:
                    os.remove(part_path)
                except OSError:
                    pass
        if i < attempts - 1:
            # 杀毒软件扫描刚写完的 HTML 可能短暂阻塞浏览器读取，稍候重试
            time.sleep(2 * (i + 1))
    return False, None, f"{last_hint}（已重试 {attempts} 次）"


def copy_pdf_to(src, dst_dir, tries=3, delay=0.5):
    """把已生成的 PDF 复制一份到另存目录，返回 (落位路径或 None, 提示)。

    原报告不动，只是复制；目标同名文件被 PDF 阅读器占用时改用带时间戳的
    备用名，保证本轮产物不因占用而丢失。另存失败不应影响报告生成，
    因此这里只返回提示，由调用方打印。
    """
    dst_dir = os.path.abspath(dst_dir)
    name = os.path.basename(src)
    dst = os.path.join(dst_dir, name)
    try:
        os.makedirs(dst_dir, exist_ok=True)
        shutil.copy2(src, dst)
        return dst, ""
    except PermissionError:
        pass  # 同名文件被占用，走备用名
    except OSError as e:
        return None, f"复制失败（{e}）"

    base, ext = os.path.splitext(dst)
    alt = f"{base}_{time.strftime('%Y%m%d-%H%M%S')}{ext}"
    for _ in range(tries):
        try:
            shutil.copy2(src, alt)
            return alt, "同名文件被占用，已改存为备用名"
        except PermissionError:
            alt = f"{base}_{time.strftime('%Y%m%d-%H%M%S')}{ext}"
            time.sleep(delay)
        except OSError as e:
            return None, f"复制失败（{e}）"
    return None, "目标文件被长期占用，无法另存"


def _cleanup_stale_alts(pdf_path, keep_path):
    """落位到备用名成功后，清理同名设备的过期备用 PDF（保留本次产物）"""
    base, ext = os.path.splitext(pdf_path)
    for old in glob.glob(f"{base}_????????-??????{ext}"):
        if os.path.abspath(old) != os.path.abspath(keep_path):
            try:
                os.remove(old)
            except OSError:
                pass


# 图表位图转 JPEG 的质量：75 时与原无损位图肉眼无差，体积约降到 40%
PDF_JPEG_QUALITY = 75


def compress_pdf(pdf_path, quality=PDF_JPEG_QUALITY):
    """把 PDF 里的图表位图重编码为 JPEG，显著减小体积（原地替换）

    报告里每张折线图在 PDF 中都是一张无损位图（Chromium 打印时固定用 Flate），
    它占整个文件的 99% 体积，文字/字体可忽略。这里把每张图连同透明蒙版合成到
    白底后存成 JPEG 再写回，图表外观不变、体积大幅下降。

    依赖 PyMuPDF + Pillow；缺失或 PDF 被占用时静默跳过，不影响报告生成。
    返回 (是否成功, 原大小, 新大小, 提示)。
    """
    size_before = os.path.getsize(pdf_path) if os.path.exists(pdf_path) else 0
    try:
        import io

        import fitz
        from PIL import Image
    except Exception as e:
        return False, size_before, size_before, f"未安装 PyMuPDF/Pillow，跳过压缩（{e}）"

    doc = None
    part_path = f"{pdf_path}.compressing"
    try:
        doc = fitz.open(pdf_path)
        done = set()          # 同一张图可能被多页引用，只处理一次
        total = replaced = 0
        for page in doc:
            for img in page.get_images(full=True):
                xref = img[0]
                total += 1
                if xref in done:
                    continue
                done.add(xref)
                info = doc.extract_image(xref)
                if not info or not info.get("image"):
                    continue
                base = Image.open(io.BytesIO(info["image"]))
                smask_ref = info.get("smask")
                if smask_ref:
                    # 有透明蒙版：合成到白底（页面背景为白色，视觉效果一致），再丢弃蒙版
                    mask = Image.open(io.BytesIO(
                        doc.extract_image(smask_ref)["image"])).convert("L")
                    base = base.convert("RGB")
                    flat = Image.new("RGB", base.size, (255, 255, 255))
                    flat.paste(base, mask=mask)
                    base = flat
                else:
                    base = base.convert("RGB")

                buf = io.BytesIO()
                base.save(buf, "JPEG", quality=quality, optimize=True, subsampling=2)
                page.replace_image(xref, stream=buf.getvalue())
                if smask_ref:
                    doc.xref_set_key(xref, "SMask", "null")
                replaced += 1

        if not replaced:
            return False, size_before, size_before, "未找到可压缩的图表位图"

        # 先写到临时文件，成功后原子替换，避免中途失败损坏原 PDF
        doc.save(part_path, garbage=4, deflate=True, clean=True)
        doc.close()
        doc = None
        os.replace(part_path, pdf_path)
        size_after = os.path.getsize(pdf_path)
        saved = (1 - size_after / size_before) * 100 if size_before else 0
        return (True, size_before, size_after,
                f"压缩 {replaced}/{total} 张图表位图（JPEG q={quality}），"
                f"{size_before / 1048576:.1f} MB → {size_after / 1048576:.1f} MB（-{saved:.0f}%）")
    except PermissionError:
        return False, size_before, size_before, "PDF 被其他程序占用，跳过压缩"
    except Exception as e:
        return False, size_before, size_before, f"压缩失败：{e}"
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass
        if os.path.exists(part_path):
            try:
                os.remove(part_path)
            except OSError:
                pass
