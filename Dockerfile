FROM python:3.13-slim-bookworm
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ghostscript poppler-utils tesseract-ocr tesseract-ocr-ara libzbar0 libfribidi0 \
        fonts-noto-core fonts-hosny-amiri fonts-dejavu-core fonts-liberation fonts-crosextra-carlito fonts-crosextra-caladea \
    && (apt-get install -y --no-install-recommends libreoffice-writer-nogui libreoffice-calc-nogui \
            libreoffice-impress-nogui libreoffice-draw-nogui \
        || apt-get install -y --no-install-recommends libreoffice-writer libreoffice-calc \
            libreoffice-impress libreoffice-draw) \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py ./
COPY assets ./assets
RUN python phone.py && python smoke.py
CMD ["python", "-u", "bot.py"]
