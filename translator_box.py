import ctypes
ctypes.windll.shcore.SetProcessDpiAwareness(1)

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
    def __init__(self, tesseract_path):
        pytesseract.pytesseract.tesseract_cmd = tesseract_path

    def read_screen(self, monitor_box):
        with MSS() as sct:
            screenshot = sct.grab(monitor_box)
            img = Image.frombytes('RGB', (screenshot.width, screenshot.height), screenshot.rgb)
            img_gray = img.convert('L')

            data = pytesseract.image_to_data(
                img_gray, config='--psm 6', output_type=pytesseract.Output.DICT
            )

            valid_words = []
            for i in range(len(data['text'])):
                if int(data['conf'][i]) > 30:
                    valid_words.append({
                        'text': data['text'][i],
                        'left': data['left'][i],
                        'top': data['top'][i],
                        'width': data['width'][i],
                        'height': data['height'][i]
                    })

            lines_data = self._group_into_lines(valid_words)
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
    def __init__(self):
        self.translator = GoogleTranslator(source='en', target='fa')
        self.cache = {}

    def translate_line(self, text):
        text = text.strip()
        if not text:
            return ""
        if text in self.cache:
            return self.cache[text]
        try:
            result = self.translator.translate(text)
            self.cache[text] = result
            return result
        except Exception:
            return ""

    def clear_cache(self):
        self.cache.clear()


# ==========================================================
# بخش سوم: Text Renderer (افکت شیشه‌ای + متن روی هر خط)
# ==========================================================
class TextRenderer:
    def __init__(self, font_path):
        self.font_path = font_path

    def render(self, base_img, lines_data, translations):
        if not lines_data:
            return None

        img = base_img.copy().convert('RGBA')

        # --- مرحله ۱: اعمال افکت شیشه‌ای روی باکس هر خط ---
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

        # بلور منطقه برای محو کردن متن اصلی
        region = img.crop((x0, y0, x1, y1))
        blurred = region.filter(ImageFilter.GaussianBlur(radius=3))
        img.paste(blurred, (x0, y0))

        # تیرگی شیشه‌ای متعادل (نه خیلی تیره، نه خیلی روشن)
        tint = Image.new('RGBA', (x1 - x0, y1 - y0), (15, 15, 25, 130))
        img.paste(tint, (x0, y0), tint)

    def _draw_persian_text(self, draw, fa_text, line):
        """رسم متن فارسی با بهترین سایز فونت که در باکس خط جا شود"""
        max_w = line['width']
        max_h = line['height']

        best_size = 8
        best_visual_lines = []

        # جستجوی بهترین سایز فونت از بزرگ به کوچک
        for size in range(int(max_h) + 2, 7, -1):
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

        # اگر هیچ سایزی جا نشد، کوچکترین سایز را استفاده کن
        if not best_visual_lines:
            font = ImageFont.truetype(self.font_path, 8)
            best_visual_lines = self._wrap_persian_text(fa_text, font, max_w - 6, draw)
            if not best_visual_lines:
                best_visual_lines = [get_display(arabic_reshaper.reshape(fa_text))]
        else:
            font = ImageFont.truetype(self.font_path, best_size)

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
        self.translator = TranslationManager()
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
    def translate_loop(self):
        if not self.monitor_box:
            return

        try:
            self.root.update()

            # ۱. گرفتن اسکرین‌شات + OCR
            img, lines_data = self.ocr.read_screen(self.monitor_box)

            # ۲. بررسی تغییر متن — فقط اگر متن تغییر کرد ترجمه کن
            current_signature = "|".join([l['text'] for l in lines_data])

            if current_signature != self.last_signature:
                self.last_signature = current_signature
                self.cached_translations = []
                for line in lines_data:
                    fa = self.translator.translate_line(line['text'])
                    self.cached_translations.append(fa)

            # ۳. رندر در هر فریم (حتی اگر متن تغییر نکرده، تصویر زیر ممکن است عوض شود)
            if lines_data and self.cached_translations:
                final_img = self.renderer.render(
                    img, lines_data, self.cached_translations
                )
            else:
                final_img = img  # متنی پیدا نشد، فقط تصویر خام

            # ۴. نمایش
            if final_img:
                tk_img = ImageTk.PhotoImage(final_img)
                self.canvas.delete("all")
                self.canvas.create_image(0, 0, anchor=tk.NW, image=tk_img)
                self.canvas.image = tk_img

        except Exception as e:
            print(f"Error in loop: {e}")

        if self.monitor_box:
            self.root.after(300, self.translate_loop)

    def run(self):
        keyboard.add_hotkey('ctrl+alt+t', self.start_draw_mode)

        def check_esc():
            if self.is_drawing_mode:
                self.cancel_draw()
            elif self.monitor_box:
                self.monitor_box = None
                self.canvas.delete("all")
                self.root.attributes('-alpha', 0.0)

        keyboard.add_hotkey('escape', check_esc)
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