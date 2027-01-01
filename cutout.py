"""قص الشخص من الصورة. برنامج لوحده عشان الرام، وما بيستوردش media لأنه بيمسح ملفات الشغل أول ما يفتح."""
import os
import sys

import numpy
import onnxruntime
from PIL import Image

HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'assets')


def cut(source, out):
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


if __name__ == '__main__':
    cut(sys.argv[1], sys.argv[2])
