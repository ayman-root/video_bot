"""الستيكر: قص الشخص أو مربع أو الصورة كاملة، وكلام عليه. المقاس مناسب لتليجرام وواتساب (512×512 وأقل من 100 كيلو)."""
import os
import subprocess
import sys
import unicodedata

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

import media
import texts as T

HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'assets')
SIDE, MAX_TEXT = 512, 60


# ---------- قص الشخص ----------
def cut(source, out):
    """بيتشغل في برنامج لوحده، عشان الرام ترجع كلها بعد ما يخلص."""
    import numpy
    import onnxruntime
    options = onnxruntime.SessionOptions()
    options.intra_op_num_threads = 1
    options.enable_cpu_mem_arena = options.enable_mem_pattern = False
    options.graph_optimization_level = onnxruntime.GraphOptimizationLevel.ORT_ENABLE_BASIC      # رام أقل بكتير
    model = onnxruntime.InferenceSession(os.path.join(HERE, 'u2netp.onnx'), options, providers=['CPUExecutionProvider'])
    with Image.open(source) as image:
        image = image.convert('RGB')
    data = numpy.asarray(image.resize((320, 320), Image.Resampling.LANCZOS), numpy.float32)
    data = (data / max(data.max(), 1) - [0.485, 0.456, 0.406]) / [0.229, 0.224, 0.225]
    found = model.run(None, {model.get_inputs()[0].name: data.astype(numpy.float32).transpose(2, 0, 1)[None]})[0][0, 0]
    found = (found - found.min()) / max(found.max() - found.min(), 1e-6)
    found = numpy.clip((found - 0.15) / 0.7, 0, 1)          # يشيل الضباب اللي حوالين الشخص
    image.putalpha(Image.fromarray((found * 255).astype('uint8')).resize(image.size, Image.Resampling.LANCZOS))
    image.save(out)


def cut_person(image, folder):
    source, out = os.path.join(folder, 'whole.png'), os.path.join(folder, 'person.png')
    image.convert('RGB').save(source)
    done = subprocess.run([sys.executable, os.path.abspath(__file__), source, out], capture_output=True, timeout=90,
                          env={**media.SAFE_ENV, 'MALLOC_ARENA_MAX': '1'})
    if done.returncode or not os.path.exists(out):
        media.log.warning("قص الشخص: %s %s", done.returncode, done.stderr[-300:])
        raise media.Problem(T.STICKER_CUT_FAILED)
    with Image.open(out) as image:
        image = image.convert('RGBA')
    solid = image.getchannel('A').point(lambda a: 255 if a > 60 else 0)
    place = solid.getbbox()
    if not place or sum(solid.histogram()[255:]) < image.width * image.height * 0.02:
        raise media.Problem(T.STICKER_CUT_FAILED)
    return image.crop(place)


def outline(image, width=7):
    """حدود بيضا حوالين الشخص، زي الستيكرات."""
    alpha = image.getchannel('A')
    edge = alpha.point(lambda a: 255 if a > 110 else 0).filter(ImageFilter.MaxFilter(width * 2 + 1)).filter(ImageFilter.GaussianBlur(1.2))
    under = Image.new('RGBA', image.size, 'white')
    under.putalpha(ImageChops.lighter(edge, alpha))
    under.alpha_composite(image)
    return under


# ---------- الكلام ----------
def clean_text(text):
    """الخط مفيهوش إيموجي، فبنشيلها بدل ما تظهر مربعات."""
    text = ''.join(c for c in text if c == '\n' or unicodedata.category(c) not in ('So', 'Sk', 'Cs', 'Co', 'Cn', 'Cc', 'Cf', 'Me')
                   and not 0xFE00 <= ord(c) <= 0xFE0F)
    return ' '.join(text.split())


def split_lines(words, font, width):
    lines = []
    for word in words:
        if lines and font.getlength(f'{lines[-1]} {word}') <= width:
            lines[-1] += f' {word}'
        else:
            lines.append(word)
    return lines


def write(canvas, text):
    draw = ImageDraw.Draw(canvas)
    for size in range(88, 23, -4):
        font, stroke = ImageFont.truetype(os.path.join(HERE, 'Cairo-Black.ttf'), size), max(4, size // 9)
        lines = split_lines(text.split(), font, SIDE - 24 - stroke * 2)
        if len(lines) <= (1 if size > 64 else 2 if size > 40 else 3) and all(
                font.getlength(line) <= SIDE - 24 - stroke * 2 for line in lines):
            break
    step, bottom = round(size * 1.3), SIDE - 10 - stroke
    for number, line in enumerate(reversed(lines)):
        box = draw.textbbox((0, 0), line, font=font, anchor='ms')
        low = box[3] if number == 0 else 0
        if number == 0:
            bottom -= low
        draw.text((SIDE // 2, bottom - number * step), line, font=font, anchor='ms', fill='white', stroke_width=stroke, stroke_fill='#111111')


# ---------- الستيكر ----------
def make(source, out, folder, shape, text=''):
    with Image.open(source) as image:
        image = media.light(image, 1024).convert('RGBA')
    if shape == 'cut':
        image, room = cut_person(image, folder), SIDE - 20
    elif shape == 'square':
        side, room = min(image.size), SIDE
        left, top = (image.width - side) // 2, (image.height - side) // 4      # الوش غالبًا فوق النص
        image = image.crop((left, top, left + side, top + side))
    else:
        room = SIDE
    ratio = room / max(image.size)
    image = image.resize([max(1, round(s * ratio)) for s in image.size], Image.Resampling.LANCZOS)
    canvas = Image.new('RGBA', (SIDE, SIDE), (0, 0, 0, 0))
    canvas.paste(image, ((SIDE - image.width) // 2, (SIDE - image.height) // 2))
    if shape == 'cut':
        canvas = outline(canvas)
    if text:
        write(canvas, text)
    for quality in (90, 80, 65, 50, 35, 20, 8):
        canvas.save(out, 'WEBP', quality=quality, method=4)
        if os.path.getsize(out) <= 98_000:
            break
    return out


if __name__ == '__main__':
    cut(sys.argv[1], sys.argv[2])
