import ctypes
ctypes.windll.shcore.SetProcessDpiAwareness(1)

import threading
from concurrent.futures import ThreadPoolExecutor

import keyboard
import pytesseract
from mss import MSS
from PIL import Image, ImageDraw, ImageTk, ImageFont, ImageFilter
import tkinter as tk
from deep_translator import GoogleTranslator
import arabic_reshaper
from bidi.algorithm import get_display

# ==========================================================
# بخش اول: OCR Reader
# ==========================================================
class OCRReader:
    def __init__(self, tesseract_path, upscale=2.0, min_conf=45):
        pytesseract.pytesseract.tesseract_cmd = tesseract_path
        # FIX #8: small subtitle text is a common OCR failure mode.
        # Upscaling before OCR + a slightly higher confidence floor cuts
        # down on garbage words that were poisoning translations.
        self.upscale = upscale
        self.min_conf = min_conf

    def read_screen(self, monitor_box):
        with MSS() as sct:
            screenshot = sct.grab(monitor_box)
            img = Image.frombytes('RGB', (screenshot.width, screenshot.height), screenshot.rgb)

            if self.upscale and self.upscale != 1.0:
                new_size = (int(img.width * self.upscale), int(img.height * self.upscale))
                ocr_img = img.resize(new_size, Image.LANCZOS)
            else:
                ocr_img = img

            img_gray = ocr_img.convert('L')

            data = pytesseract.image_to_data(
                img_gray, config='--psm 6', output_type=pytesseract.Output.DICT
            )

            scale = self.upscale if self.upscale else 1.0
            valid_words = []
            for i in range(len(data['text'])):
                if int(data['conf'][i]) > self.min_conf and data['text'][i].strip():
                    valid_words.append({
                        'text': data['text'][i],
                        # scale coordinates back down to the ORIGINAL (non-upscaled)
                        # image, since that's what we render/blur on screen
                        'left': data['left'][i] / scale,
                        'top': data['top'][i] / scale,
                        'width': data['width'][i] / scale,
                        'height': data['height'][i] / scale
                    })

            lines_data = self._group_into_lines(valid_words)
            # return the ORIGINAL (not upscaled) screenshot for rendering
            return img, lines_data

    def _group_into_lines(self, words):
        if not words:
            return []
        words.sort(key=lambda w: w['top'])
        lines = []
        current_line_words = [words[0]]

        for word in words[1:]:
            if abs(word['top'] - current_line_words[0]['top']) > 8:
                lines.append(current_line_words)
                current_line_words = [word]
            else:
                current_line_words.append(word)
        lines.append(current_line_words)

        lines_data = []
        for line_words in lines:
            min_x = min(w['left'] for w in line_words) - 4
            min_y = min(w['top'] for w in line_words) - 2
            max_x = max(w['left'] + w['width'] for w in line_words) + 4
            max_y = max(w['top'] + w['height'] for w in line_words) + 2
            line_text = " ".join([w['text'] for w in line_words])
            lines_data.append({
                "min_x": min_x, "min_y": min_y,
                "max_x": max_x, "max_y": max_y,
                "width": max_x - min_x,
                "height": max_y - min_y,
                "text": line_text
            })
        return lines_data


# ==========================================================
# بخش دوم: Translation Manager (ترجمه خط به خط + کش)
# ==========================================================
class TranslationManager:
    def __init__(self, source='en', target='fa'):
        # FIX #8: source was hardcoded to 'en'. Pass source='auto' if your
        # source material isn't always English.
        self.translator = GoogleTranslator(source=source, target=target)
        self.cache = {}
        self._lock = threading.Lock()

    def translate_line(self, text):
        text = text.strip()
        if not text:
            return ""
        with self._lock:
            cached = self.cache.get(text)
        if cached is not None:
            return cached
        try:
            result = self.translator.translate(text)
        except Exception:
            result = ""
        with self._lock:
            self.cache[text] = result
        return result

    def translate_lines_parallel(self, texts, max_workers=6):
        """
        FIX #6: translate all lines of a frame concurrently instead of
        sequentially. Each call is a blocking network request; doing them
        one after another means total latency = N * request_time. Running
        them in a small thread pool collapses that to roughly one
        request_time (Python threads are fine here since translate_line
        is I/O-bound, waiting on the network, not CPU-bound).
        """
        results = [""] * len(texts)
        if not texts:
            return results
        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            future_to_idx = {ex.submit(self.translate_line, t): i for i, t in enumerate(texts)}
            for fut in future_to_idx:
                idx = future_to_idx[fut]
                try:
                    results[idx] = fut.result()
                except Exception:
                    results[idx] = ""
        return results

    def clear_cache(self):
        with self._lock:
            self.cache.clear()


# ==========================================================
# بخش سوم: Text Renderer (افکت شیشه‌ای + متن روی هر خط)
# ==========================================================
class TextRenderer:
    def __init__(self, font_path):
        self.font_path = font_path
        # FIX #7: cache the (font_size, wrapped_lines) result per
        # (text, box_w, box_h) so the "search every size from tall to 8"
        # loop only runs once per distinct line, not every 300ms.
        self._font_cache = {}

    def render(self, base_img, lines_data, translations):
        if not lines_data:
            return None

        img = base_img.copy().convert('RGBA')

        # --- مرحله ۱: اعمال افکت شیشه‌ای روی باکس هر خط ---
        # NOTE: this still runs every frame on purpose. The pixels under the
        # box change every frame (it's video), so skipping the blur when the
        # *text* hasn't changed would leave a stale, un-blurred video frame
        # showing through. What we optimize instead is the cost of the blur
        # itself (see _apply_glass).
        for line, fa_text in zip(lines_data, translations):
            if not fa_text:
                continue
            self._apply_glass(img, line)

        # --- مرحله ۲: رسم متن فارسی روی هر خط ---
        overlay = Image.new('RGBA', img.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)

        for line, fa_text in zip(lines_data, translations):
            if not fa_text:
                continue
            self._draw_persian_text(draw, fa_text, line)

        img_final = Image.alpha_composite(img, overlay)
        return img_final.convert('RGB')

    def _apply_glass(self, img, line):
        """اعمال بلور + تیرگی شیشه‌ای فقط روی باکس خط"""
        x0 = max(0, int(line['min_x']) - 3)
        y0 = max(0, int(line['min_y']) - 3)
        x1 = min(img.width, int(line['max_x']) + 3)
        y1 = min(img.height, int(line['max_y']) + 3)

        if x1 <= x0 or y1 <= y0:
            return

        # FIX #2 (real perf win, not skipping the blur): downscale the
        # region before blurring, then scale back up. GaussianBlur cost
        # scales with pixel count, so blurring a region at 1/4 area is
        # roughly ~4x cheaper, and since we're already about to blur it,
        # the extra softness from the resize is not visually noticeable.
        region = img.crop((x0, y0, x1, y1))
        w, h = region.size
        small_w, small_h = max(1, w // 3), max(1, h // 3)
        small = region.resize((small_w, small_h), Image.BILINEAR)
        small_blurred = small.filter(ImageFilter.GaussianBlur(radius=2))
        blurred = small_blurred.resize((w, h), Image.BILINEAR)
        img.paste(blurred, (x0, y0))

        # تیرگی شیشه‌ای متعادل (نه خیلی تیره، نه خیلی روشن)
        tint = Image.new('RGBA', (x1 - x0, y1 - y0), (15, 15, 25, 130))
        img.paste(tint, (x0, y0), tint)

    def _draw_persian_text(self, draw, fa_text, line):
        """رسم متن فارسی با بهترین سایز فونت که در باکس خط جا شود"""
        max_w = line['width']
        max_h = line['height']

        # FIX #7: cache key groups lines that will pick the same font/wrap
        cache_key = (fa_text, round(max_w), round(max_h))
        cached = self._font_cache.get(cache_key)

        if cached is not None:
            best_size, best_visual_lines = cached
            font = ImageFont.truetype(self.font_path, best_size)
        else:
            best_size = 8
            best_visual_lines = []

            # step by 2 instead of 1: halves the number of font loads /
            # wrap attempts with negligible visual difference in final size
            for size in range(int(max_h) + 2, 7, -2):
                try:
                    font = ImageFont.truetype(self.font_path, size)
                except Exception:
                    continue

                visual_lines = self._wrap_persian_text(fa_text, font, max_w - 6, draw)
                if not visual_lines:
                    continue

                ascent, descent = font.getmetrics()
                line_h = ascent + descent + 2
                total_h = len(visual_lines) * line_h
                total_w = max(
                    (draw.textlength(vl, font=font) for vl in visual_lines),
                    default=0
                )

                if total_h <= max_h + 4 and total_w <= max_w + 6:
                    best_size = size
                    best_visual_lines = visual_lines
                    break

            if not best_visual_lines:
                font = ImageFont.truetype(self.font_path, 8)
                best_size = 8
                best_visual_lines = self._wrap_persian_text(fa_text, font, max_w - 6, draw)
                if not best_visual_lines:
                    best_visual_lines = [get_display(arabic_reshaper.reshape(fa_text))]
            else:
                font = ImageFont.truetype(self.font_path, best_size)

            self._font_cache[cache_key] = (best_size, best_visual_lines)

        ascent, descent = font.getmetrics()
        line_h = ascent + descent + 2
        total_h = len(best_visual_lines) * line_h

        # وسط‌چین عمودی
        y_start = line['min_y'] + (line['height'] - total_h) / 2

        for i, vline in enumerate(best_visual_lines):
            text_w = draw.textlength(vline, font=font)
            x = line['min_x'] + (line['width'] - text_w) / 2
            y = y_start + i * line_h

            # سایه متن برای خوانایی بهتر روی شیشه
            draw.text((x + 1, y + 1), vline, font=font, fill=(0, 0, 0, 200))
            # متن اصلی
            draw.text((x, y), vline, font=font, fill=(255, 255, 255, 255))

    def _wrap_persian_text(self, logical_text, font, max_width, draw):
        words = logical_text.split()
        if not words:
            return []

        visual_lines = []
        current_line_words = []
        current_width = 0
        space_width = draw.textlength(" ", font=font)

        for word in words:
            visual_word = get_display(arabic_reshaper.reshape(word))
            word_width = draw.textlength(visual_word, font=font)

            if current_width + word_width > max_width and current_line_words:
                logical_line = " ".join(current_line_words)
                visual_lines.append(get_display(arabic_reshaper.reshape(logical_line)))
                current_line_words = [word]
                current_width = word_width + space_width
            else:
                current_line_words.append(word)
                current_width += word_width + space_width

        if current_line_words:
            logical_line = " ".join(current_line_words)
            visual_lines.append(get_display(arabic_reshaper.reshape(logical_line)))

        return visual_lines


# ==========================================================
# بخش چهارم: Overlay UI
# ==========================================================
class OverlayUI:
    def __init__(self):
        self.ocr = OCRReader(r'C:\Program Files\Tesseract-OCR\tesseract.exe')
        self.translator = TranslationManager(source='en', target='fa')
        self.renderer = TextRenderer(r"C:\Windows\Fonts\tahoma.ttf")

        # تنظیمات پنجره
        self.root = tk.Tk()
        self.root.overrideredirect(True)
        self.root.attributes('-topmost', True)
        self.root.attributes('-alpha', 0.0)
        self.root.configure(bg='black')

        self.canvas = tk.Canvas(self.root, highlightthickness=0, bg='black')
        self.canvas.pack(fill=tk.BOTH, expand=True)

        # متغیرهای حالت
        self.start_x = None
        self.start_y = None
        self.rect = None
        self.is_drawing_mode = False
        self.monitor_box = None
        self.last_signature = None
        self.cached_translations = []
        # FIX #1: guards against overlapping worker threads if a frame
        # somehow takes longer than expected
        self._worker_running = False

        # بایند ماوس
        self.canvas.bind("<ButtonPress-1>", self.on_press)
        self.canvas.bind("<B1-Motion>", self.on_drag)
        self.canvas.bind("<ButtonRelease-1>", self.on_release)

    # --- ترفندهای ویندوز ---
    def make_click_through(self):
        try:
            hwnd = int(self.root.frame(), 16)
            styles = ctypes.windll.user32.GetWindowLongW(hwnd, -20)
            ctypes.windll.user32.SetWindowLongW(hwnd, -20, styles | 0x00080020)
        except Exception:
            pass

    def make_clickable(self):
        try:
            hwnd = int(self.root.frame(), 16)
            styles = ctypes.windll.user32.GetWindowLongW(hwnd, -20)
            ctypes.windll.user32.SetWindowLongW(hwnd, -20, (styles & ~0x00000020) | 0x00080000)
        except Exception:
            pass

    # --- رویدادهای ماوس ---
    def on_press(self, event):
        if self.is_drawing_mode:
            self.start_x, self.start_y = event.x, event.y

    def on_drag(self, event):
        if self.is_drawing_mode and self.start_x is not None:
            if self.rect:
                self.canvas.delete(self.rect)
            self.rect = self.canvas.create_rectangle(
                self.start_x, self.start_y, event.x, event.y,
                outline='white', width=2
            )

    def on_release(self, event):
        if not self.is_drawing_mode:
            return
        self.is_drawing_mode = False
        self.canvas.delete(self.rect)
        self.root.config(cursor="")

        left, top = min(self.start_x, event.x), min(self.start_y, event.y)
        width, height = abs(event.x - self.start_x), abs(event.y - self.start_y)

        if width > 30 and height > 30:
            self.monitor_box = {
                "top": top, "left": left,
                "width": width, "height": height
            }
            self.root.geometry(f"{width}x{height}+{left}+{top}")
            self.root.attributes('-alpha', 0.98)
            self.make_click_through()

            # جلوگیری از کپچر شدن پنجره توسط mss
            try:
                hwnd = int(self.root.frame(), 16)
                ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, 0x11)
            except Exception:
                pass

            # ریست حالت
            self.last_signature = None
            self.translator.clear_cache()
            self.cached_translations = []
            self.translate_loop()
        else:
            self.cancel_draw()

    def start_draw_mode(self):
        self.canvas.delete("all")
        self.monitor_box = None
        self.translator.clear_cache()
        self.last_signature = None
        self.cached_translations = []
        self.is_drawing_mode = True
        self.make_clickable()

        w, h = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        self.root.geometry(f"{w}x{h}+0+0")
        self.root.attributes('-alpha', 0.2)
        self.root.config(cursor="cross")

    def cancel_draw(self):
        self.is_drawing_mode = False
        self.monitor_box = None
        self.root.config(cursor="")
        self.root.attributes('-alpha', 0.0)
        self.make_click_through()

    # --- چرخه اصلی ترجمه ---
    # FIX #1 + #6: the heavy work (screenshot, OCR, translation) now runs on
    # a background thread. Only the final canvas update touches Tkinter, and
    # it does so via root.after(0, ...), which is the only thread-safe way
    # to hand results back to the main thread.
    def translate_loop(self):
        if not self.monitor_box or self._worker_running:
            return
        box = dict(self.monitor_box)  # snapshot, in case the user redraws mid-frame
        self._worker_running = True
        threading.Thread(target=self._worker, args=(box,), daemon=True).start()

    def _worker(self, box):
        try:
            img, lines_data = self.ocr.read_screen(box)
            current_signature = "|".join(l['text'] for l in lines_data)

            if current_signature != self.last_signature:
                texts = [l['text'] for l in lines_data]
                translations = self.translator.translate_lines_parallel(texts)
            else:
                translations = self.cached_translations

            self.root.after(0, self._on_worker_done, img, lines_data, translations, current_signature, box)
        except Exception as e:
            print(f"Error in worker: {e}")
            self.root.after(0, self._on_worker_error, box)

    def _on_worker_done(self, img, lines_data, translations, signature, box):
        self._worker_running = False
        self.last_signature = signature
        self.cached_translations = translations

        if lines_data and translations:
            final_img = self.renderer.render(img, lines_data, translations)
        else:
            final_img = img

        if final_img:
            tk_img = ImageTk.PhotoImage(final_img)
            self.canvas.delete("all")
            self.canvas.create_image(0, 0, anchor=tk.NW, image=tk_img)
            self.canvas.image = tk_img

        if self.monitor_box == box:
            self.root.after(300, self.translate_loop)

    def _on_worker_error(self, box):
        self._worker_running = False
        if self.monitor_box == box:
            self.root.after(300, self.translate_loop)

    def run(self):
        # FIX #4: keyboard's listener thread must never touch Tkinter
        # directly. Marshal every hotkey callback onto the main thread.
        keyboard.add_hotkey('ctrl+alt+t', lambda: self.root.after(0, self.start_draw_mode))

        def check_esc():
            if self.is_drawing_mode:
                self.cancel_draw()
            elif self.monitor_box:
                self.monitor_box = None
                self.canvas.delete("all")
                self.root.attributes('-alpha', 0.0)

        keyboard.add_hotkey('escape', lambda: self.root.after(0, check_esc))
        self.root.mainloop()


# ==========================================================
# نقطه شروع
# ==========================================================
if __name__ == "__main__":
    print("برنامه اجرا شد.")
    print("Ctrl+Alt+T = کشیدن باکس انتخاب")
    print("ESC = خروج/لغو")
    app = OverlayUI()
    app.run()