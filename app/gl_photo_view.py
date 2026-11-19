"""OpenGL-просмотр фото с шейдерами (T2.5). Fallback на CPU при отсутствии GL."""

from __future__ import annotations

import logging

from PySide6.QtCore import Qt, QSize
from PySide6.QtGui import QImage, QPixmap, QOpenGLShader, QOpenGLShaderProgram
from PySide6.QtOpenGLWidgets import QOpenGLWidget
from PySide6.QtWidgets import QVBoxLayout, QWidget

logger = logging.getLogger(__name__)

_VERT = """
#version 330 core
layout(location=0) in vec2 aPos;
layout(location=1) in vec2 aTex;
out vec2 vTex;
uniform mat4 uMVP;
void main() {
    gl_Position = uMVP * vec4(aPos, 0.0, 1.0);
    vTex = aTex;
}
"""

_FRAG = """
#version 330 core
in vec2 vTex;
out vec4 fragColor;
uniform sampler2D uTex;
uniform float uExposure;
uniform float uContrast;
uniform float uSaturation;
void main() {
    vec4 c = texture(uTex, vTex);
    c.rgb *= pow(2.0, uExposure);
    c.rgb = (c.rgb - 0.5) * uContrast + 0.5;
    float l = dot(c.rgb, vec3(0.299, 0.587, 0.114));
    c.rgb = mix(vec3(l), c.rgb, uSaturation);
    fragColor = c;
}
"""


class _GLWidget(QOpenGLWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._program: QOpenGLShaderProgram | None = None
        self._texture = None
        self._image: QImage | None = None
        self._exposure = 0.0
        self._contrast = 1.0
        self._saturation = 1.0
        self._vbo = None

    def set_image(self, image: QImage):
        self._image = image
        self.update()

    def set_adjustments(self, exposure=0.0, contrast=1.0, saturation=1.0):
        self._exposure = exposure
        self._contrast = contrast
        self._saturation = saturation
        self.update()

    def initializeGL(self):
        from PySide6.QtOpenGL import QOpenGLBuffer, QOpenGLVertexArrayObject
        from PySide6.QtGui import QOpenGLShader, QOpenGLShaderProgram
        gl = self.context().functions() if self.context() else None
        if gl is None:
            return
        gl.glClearColor(0.1, 0.1, 0.1, 1.0)
        self._program = QOpenGLShaderProgram(self)
        self._program.addShaderFromSourceCode(QOpenGLShader.ShaderTypeBit.Vertex, _VERT)
        self._program.addShaderFromSourceCode(QOpenGLShader.ShaderTypeBit.Fragment, _FRAG)
        self._program.link()
        # quad
        import array
        verts = array.array("f", [
            -1, -1, 0, 0,
             1, -1, 1, 0,
            -1,  1, 0, 1,
             1,  1, 1, 1,
        ])
        self._vbo = QOpenGLBuffer(QOpenGLBuffer.BufferType.VertexBuffer)
        self._vbo.create()
        self._vbo.bind()
        self._vbo.allocate(verts.tobytes(), verts.buffer_info()[1] * 4)
        self._vbo.release()

    def paintGL(self):
        from PySide6.QtOpenGL import QOpenGLTexture
        gl = self.context().functions() if self.context() else None
        if gl is None or self._program is None:
            return
        gl.glClear(gl.GL_COLOR_BUFFER_BIT)
        if self._image is None or self._image.isNull():
            return
        if self._texture is None:
            self._texture = QOpenGLTexture(self._image)
            self._texture.setMinificationFilter(QOpenGLTexture.Filter.Linear)
            self._texture.setMagnificationFilter(QOpenGLTexture.Filter.Linear)
        self._texture.bind()
        self._program.bind()
        self._program.setUniformValue("uTex", 0)
        self._program.setUniformValue("uExposure", float(self._exposure))
        self._program.setUniformValue("uContrast", float(self._contrast))
        self._program.setUniformValue("uSaturation", float(self._saturation))
        # MVP identity
        from PySide6.QtGui import QMatrix4x4
        mvp = QMatrix4x4()
        self._program.setUniformValue("uMVP", mvp)
        self._vbo.bind()
        gl.glEnableVertexAttribArray(0)
        gl.glEnableVertexAttribArray(1)
        gl.glVertexAttribPointer(0, 2, gl.GL_FLOAT, False, 4 * 4, 0)
        gl.glVertexAttribPointer(1, 2, gl.GL_FLOAT, False, 4 * 4, 2 * 4)
        gl.glDrawArrays(gl.GL_TRIANGLE_STRIP, 0, 4)
        gl.glDisableVertexAttribArray(0)
        gl.glDisableVertexAttribArray(1)
        self._vbo.release()
        self._program.release()
        self._texture.release()

    def resizeGL(self, w, h):
        gl = self.context().functions() if self.context() else None
        if gl is not None:
            gl.glViewport(0, 0, w, h)


class GLPhotoView(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._gl = _GLWidget(self)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._gl)

    def load(self, path: str) -> bool:
        img = QImage(path)
        if img.isNull():
            return False
        self._gl.set_image(img)
        return True

    def set_adjustments(self, exposure=0.0, contrast=1.0, saturation=1.0):
        self._gl.set_adjustments(exposure, contrast, saturation)

    @staticmethod
    def is_available() -> bool:
        try:
            from PySide6.QtOpenGLWidgets import QOpenGLWidget
            return True
        except Exception:
            return False