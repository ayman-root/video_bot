"""بيتشغل وقت بناء السيرفر: لو أداة مش شغالة البناء يقف، والنسخة القديمة تفضل شغالة."""
import os

from docx import Document

import docs
import media

assert docs.READY, "برامج الملفات ناقصة"
with media.workspace() as folder:
    source = os.path.join(folder, 'a.docx')
    document = Document()
    document.add_paragraph("هذا نص عربي للتجربة على الخادم")
    document.save(source)
    pdf = docs.to_pdf(source, folder, '.docx')
    assert docs.is_arabic(docs.pdf_text(pdf))
    docs.to_word(pdf, folder)
    docs.text_word(pdf, folder)
    assert docs.images(pdf, folder)
    try:
        docs.compress(pdf, folder)
    except media.Problem as error:
        assert str(error) == docs.T.DOC_SMALL
    assert docs.is_arabic(docs.ocr(docs.images(pdf, folder)[0])), "قراءة الصور"
    import segno
    code = os.path.join(folder, 'qr.png')
    segno.make("تجربة", micro=False).save(code, scale=8)
    assert media.read_qr(code) == "تجربة"
print("كل أدوات الملفات شغالة")

import bot  # noqa: E402,F401  الملف الرئيسي بيفتح سليم
