"""أدوات الملفات: Word وPDF وExcel وPowerPoint. محتاجة برامج Dockerfile (LibreOffice وpoppler وghostscript)."""
import os
import pwd
import re
import shutil
import subprocess
import sys
import tempfile

from PIL import Image, ImageOps

import texts as T
from media import Problem, WORK, log
from media import workspace as media_workspace

READY = bool(shutil.which('soffice') and shutil.which('pdftoppm') and shutil.which('gs'))
OFFICE = {'.doc', '.docx', '.odt', '.rtf', '.txt', '.xls', '.xlsx', '.ods', '.csv', '.ppt', '.pptx', '.odp'}
OCR = bool(shutil.which('tesseract'))
MAX_OCR_PAGES = 5
MAX_WORD_PAGES, MAX_IMAGE_PAGES, MAX_MERGE = 40, 20, 10
TIMEOUT = 240


def run(args, box):
    """يشغّل برنامج خارجي على ملف المستخدم، من غير ما يشوف توكن البوت."""
    who = {}
    if os.geteuid() == 0:
        nobody = pwd.getpwnam('nobody')
        for root, _, files in os.walk(box):
            for path in [root] + [os.path.join(root, f) for f in files]:
                os.chown(path, nobody.pw_uid, nobody.pw_gid)
        who = {'user': nobody.pw_uid, 'group': nobody.pw_gid, 'extra_groups': []}
    done = subprocess.run(args, cwd=box, capture_output=True, timeout=TIMEOUT, **who,
                          env={'PATH': os.environ.get('PATH', ''), 'HOME': box, 'LANG': 'C.UTF-8', 'TMPDIR': box, 'OMP_THREAD_LIMIT': '1'})
    if done.returncode:
        log.warning("%s: %s", os.path.basename(args[0]), done.stderr.decode('utf-8', 'replace')[-300:])
        raise Problem(T.DOC_FAILED)
    return done.stdout


class Box:
    """فولدر معزول لملف واحد، بيتمسح أول ما نخلص."""
    def __init__(self, source=None, suffix='.pdf'):
        self.source, self.suffix = source, suffix

    def __enter__(self):
        self.path = tempfile.mkdtemp(dir=WORK)
        if self.source:
            self.file = os.path.join(self.path, 'input' + self.suffix)
            shutil.copyfile(self.source, self.file)
        return self

    def __exit__(self, *_):
        shutil.rmtree(self.path, ignore_errors=True)

    def take(self, name, target):
        path = os.path.join(self.path, name)
        if not os.path.exists(path) or not os.path.getsize(path):
            raise Problem(T.DOC_FAILED)
        shutil.copyfile(path, target)
        return target


def office(box, target, *options):
    run(['soffice', f'-env:UserInstallation=file://{box.path}/profile', '--headless', '--norestore', '--nolockcheck',
         *options, '--convert-to', target, '--outdir', os.path.join(box.path, 'out'), box.file], box.path)


def open_pdf(source):
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError
    try:
        reader = PdfReader(source)
        if reader.is_encrypted and not reader.decrypt(''):
            raise Problem(T.DOC_LOCKED)
        if not len(reader.pages):
            raise Problem(T.DOC_FAILED)
        return reader
    except (PyPdfError, ValueError, KeyError, OSError):
        raise Problem(T.DOC_FAILED) from None


def pdf_text(source):
    with Box(source) as box:
        return run(['pdftotext', '-enc', 'UTF-8', box.file, '-'], box.path).decode('utf-8', 'replace')


def ocr(source):
    """يقرا الكلام من صورة، عربي وإنجليزي."""
    if not OCR:
        raise Problem(T.DOC_OFF)
    with media_workspace() as folder:
        ready = os.path.join(folder, 'ready.png')
        with Image.open(source) as image:
            image = ImageOps.exif_transpose(image).convert('L')
            if max(image.size) < 1500:      # الكلام الصغير بيتقرا أحسن لما يكبر
                image = image.resize((image.width * 2, image.height * 2), Image.Resampling.LANCZOS)
            image.thumbnail((2600, 2600))
            image.save(ready)
        with Box(ready, '.png') as box:
            text = run(['tesseract', box.file, 'stdout', '-l', 'ara+eng'], box.path).decode('utf-8', 'replace')
    lines = [re.sub(r'[\u200e\u200f\u202a-\u202e\u2066-\u2069\f]', '', x).strip() for x in text.splitlines()]
    return re.sub(r'\n{3,}', '\n\n', '\n'.join(lines)).strip()


def ocr_pdf(source):
    """للملفات المصوّرة: كل صفحة تتحول لصورة وتتقري."""
    if not OCR:
        raise Problem(T.DOC_SCANNED)
    if len(open_pdf(source).pages) > MAX_OCR_PAGES:
        raise Problem(T.DOC_PAGES.format(limit=MAX_OCR_PAGES))
    with media_workspace() as folder:
        with Box(source) as box:
            run(['pdftoppm', '-gray', '-png', '-r', '200', '-scale-to', '2600', box.file, 'page'], box.path)
            pages = [box.take(n, os.path.join(folder, n)) for n in sorted(os.listdir(box.path)) if n.startswith('page')]
        text = '\f'.join(ocr(p) for p in pages)
    if len(text.strip()) < 5:
        raise Problem(T.OCR_NONE)
    return text


def is_arabic(text):
    arabic = len(re.findall(r'[\u0600-\u06ff\ufb50-\ufdff\ufe70-\ufeff]', text))
    return arabic > 0.2 * max(1, len(re.findall(r'\w', text)))


def to_pdf(source, folder, suffix):
    with Box(source, suffix) as box:
        office(box, 'pdf')
        return box.take('out/input.pdf', os.path.join(folder, 'result.pdf'))


def to_word(source, folder):
    if len(open_pdf(source).pages) > MAX_WORD_PAGES:
        raise Problem(T.DOC_PAGES.format(limit=MAX_WORD_PAGES))
    text = pdf_text(source)
    if len(text.strip()) < 5:
        raise Problem(T.DOC_SCANNED)
    out = os.path.join(folder, 'result.docx')
    with Box(source) as box:
        if not is_arabic(text):
            # في عملية لوحدها عشان الرام ترجع بعد ما يخلص
            code = ("import sys, logging; logging.disable(50); from pdf2docx import Converter; "
                    "c = Converter(sys.argv[1]); c.convert(sys.argv[2], multi_processing=False); c.close()")
            try:
                run([sys.executable, '-W', 'ignore', '-c', code, box.file, os.path.join(box.path, 'out.docx')], box.path)
                return box.take('out.docx', out)
            except (Problem, subprocess.TimeoutExpired):
                pass
        office(box, 'docx', '--infilter=writer_pdf_import')
        return box.take('out/input.docx', out)


def tidy(line):
    """يصلّح مشاكل العربي المعروفة في ملفات PDF: ترتيب لام ألف والمسافات جنب الأرقام والإنجليزي."""
    line = re.sub(r'ا([اأإآ])ل', r'ال\1', line)
    line = re.sub(r'(?<=[\u0621-\u064a])(?=[A-Za-z0-9])|(?<=[A-Za-z0-9])(?=[\u0621-\u064a])', ' ', line)
    line = re.sub(r'\s+([،؛,])\s*', r'\1 ', line)
    return re.sub(r' {2,}', ' ', line)


def text_word(source, folder):
    """النص بس في ملف Word سهل التعديل، والعربي من اليمين."""
    from docx import Document
    from docx.oxml import OxmlElement
    open_pdf(source)
    text = pdf_text(source)
    if len(text.strip()) < 5:
        text = ocr_pdf(source)
    document = Document()
    for number, page in enumerate(text.rstrip('\f\n').split('\f')):
        if number:
            document.add_page_break()
        for line in page.splitlines():
            line = re.sub(r'[\u200e\u200f\u202a-\u202e\u2066-\u2069\x00-\x08\x0b-\x1f]', '', line).strip()
            if is_arabic(line):
                line = tidy(line)
            if not line:
                continue
            paragraph = document.add_paragraph(line)
            if is_arabic(line):
                paragraph._p.get_or_add_pPr().append(OxmlElement('w:bidi'))
                for piece in paragraph.runs:
                    piece._r.get_or_add_rPr().append(OxmlElement('w:rtl'))
    out = os.path.join(folder, 'result.docx')
    document.save(out)
    return out


def images(source, folder):
    if len(open_pdf(source).pages) > MAX_IMAGE_PAGES:
        raise Problem(T.DOC_PAGES.format(limit=MAX_IMAGE_PAGES))
    with Box(source) as box:
        run(['pdftoppm', '-jpeg', '-r', '130', '-scale-to', '2000', box.file, 'page'], box.path)
        names = sorted(f for f in os.listdir(box.path) if f.startswith('page'))
        return [box.take(n, os.path.join(folder, n)) for n in names]


def compress(source, folder):
    open_pdf(source)
    with Box(source) as box:
        run(['gs', '-sDEVICE=pdfwrite', '-dPDFSETTINGS=/ebook', '-dNOPAUSE', '-dBATCH', '-dQUIET', '-dSAFER',
             '-sOutputFile=out.pdf', box.file], box.path)
        out = box.take('out.pdf', os.path.join(folder, 'result.pdf'))
    if os.path.getsize(out) > os.path.getsize(source) * 0.95:
        raise Problem(T.DOC_SMALL)
    return out


def merge(sources, folder):
    from pypdf import PdfWriter
    writer = PdfWriter()
    for source in sources:
        for page in open_pdf(source).pages:
            writer.add_page(page)
    out = os.path.join(folder, 'result.pdf')
    writer.write(out)
    return out


def parse_pages(text):
    """'1-3, 5' -> [1, 2, 3, 5]"""
    text = ''.join(str(int(c)) if c.isdecimal() else c for c in text)
    pages = []
    for piece in re.split(r'[,،\s]+', re.sub(r'\s*[-–]\s*', '-', text).strip()):
        found = re.fullmatch(r'(\d{1,5})(?:-(\d{1,5}))?', piece)
        if not found:
            return None
        first, last = int(found[1]), int(found[2] or found[1])
        if not 1 <= first <= last:
            return None
        pages += range(first, last + 1)
    return list(dict.fromkeys(pages))


def extract(source, folder, pages):
    from pypdf import PdfWriter
    reader = open_pdf(source)
    if max(pages) > len(reader.pages):
        raise Problem(T.PAGES_OUT.format(count=len(reader.pages)))
    writer = PdfWriter()
    for number in pages:
        writer.add_page(reader.pages[number - 1])
    out = os.path.join(folder, 'result.pdf')
    writer.write(out)
    return out
