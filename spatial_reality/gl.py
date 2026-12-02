"""
Lightweight pyqtgraph / PySide6 helpers for the Sony Spatial Reality Display.

Use ``create_stereo_view`` (or ``SRDGLViewWidget`` + ``StereoPresenter``)::

    from PySide6 import QtWidgets
    import pyqtgraph.opengl as gl
    from spatial_reality.gl import create_stereo_view

    app = QtWidgets.QApplication([])
    win, presenter = create_stereo_view(units="mm", display_magnification=10)
    win.addItem(gl.GLScatterPlotItem(pos=..., size=1.0, pxMode=False))
    win.show()
    presenter.present()  # after each scene update
    # on exit: presenter.shutdown()
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Optional, Sequence, Tuple, Union

import numpy as np

from spatial_reality import bridge as srd

try:
    # PySide6 (Qt 6), imported before pyqtgraph so pyqtgraph binds to it. Qt 6
    # moved QOpenGLFramebufferObject(Format) from QtGui to QtOpenGL.
    from PySide6 import QtCore, QtGui, QtOpenGL, QtWidgets
    import pyqtgraph as pg
    import pyqtgraph.opengl as gl
    import OpenGL.GL as GL
except ImportError as exc:  # pragma: no cover
    raise ImportError(
        "spatial_reality.gl requires PySide6, pyqtgraph, and PyOpenGL"
    ) from exc


# ---------------------------------------------------------------------------
# Matrix / transform helpers
# ---------------------------------------------------------------------------
def np_to_qmatrix(mat4: np.ndarray) -> QtGui.QMatrix4x4:
    """Convert a mathematical 4x4 numpy matrix (row, col) to QMatrix4x4."""
    m = np.asarray(mat4, dtype=np.float32).reshape(4, 4)
    return QtGui.QMatrix4x4(*m.reshape(16).tolist())


def qmatrix_to_np(mat: QtGui.QMatrix4x4) -> np.ndarray:
    """Convert a QMatrix4x4 to a mathematical (row, col) numpy 4x4."""
    # QMatrix4x4.copyDataTo() is row-major (matches the 16-arg ctor; checked under PySide6).
    return np.array(mat.copyDataTo(), dtype=np.float32).reshape(4, 4)


def preview_orbit_matrix(view) -> np.ndarray:
    """
    Model-space orbit from the Qt camera (scene units), without distance.

    Composed as ``view_eye @ world @ orbit``. Pan uses ``opts['center']``;
    wheel ``distance`` is omitted so SRD object scale stays fixed.

    Pitch uses ``elev - 135`` (calibrated against the SRD eye view). Qt's
    ``GLViewWidget.viewMatrix`` uses ``elev - 90`` for its own OpenGL camera.
    """
    opts = getattr(view, "opts", None) or {}
    tr = QtGui.QMatrix4x4()
    if opts.get("rotationMethod") == "quaternion" and "rotation" in opts:
        tr.rotate(opts["rotation"])
    else:
        elev = float(opts.get("elevation", 30.0))
        azim = float(opts.get("azimuth", 45.0))
        tr.rotate(elev - 135.0, 1, 0, 0)
        tr.rotate(azim + 90.0, 0, 0, -1)
    center = opts.get("center")
    if center is not None:
        tr.translate(-float(center.x()), -float(center.y()), -float(center.z()))
    return qmatrix_to_np(tr)


def make_world_matrix(
    scale: float = 1.0,
    translation: Sequence[float] = (0.0, 0.0, 0.0),
) -> np.ndarray:
    """
    Model/world -> SRD centimeters.

    ``p_srd = scale * p_world + translation``
    """
    m = np.eye(4, dtype=np.float32)
    m[0, 0] = m[1, 1] = m[2, 2] = float(scale)
    m[0, 3], m[1, 3], m[2, 3] = map(float, translation)
    return m


def resolve_world_scale(
    units: str = "cm",
    display_magnification: float = 1.0,
    world_scale: Optional[float] = None,
) -> float:
    """
    Map plot coordinates into SRD centimeters.

    SRD view/projection matrices are in **centimeters**.

    - ``units='cm'``: scale = 1 * magnification
    - ``units='mm'``: scale = 0.1 * magnification  (1mm -> 0.1cm at mag=1)
    """
    if world_scale is not None:
        return float(world_scale)
    u = (units or "cm").strip().lower()
    if u in ("mm", "millimeter", "millimetre"):
        unit_scale = 0.1
    elif u in ("cm", "centimeter", "centimetre"):
        unit_scale = 1.0
    elif u in ("m", "meter", "metre"):
        unit_scale = 100.0
    else:
        raise ValueError(f"Unknown units {units!r}; use 'mm', 'cm', or 'm'")
    return unit_scale * float(display_magnification)


def default_scene_translation_cm() -> Tuple[float, float, float]:
    """Place the model origin at the center of the SRD viewing volume."""
    info = srd.display_info()
    screen_h_cm = info["height_m"] * 100.0
    tilt = float(info["tilt_rad"])
    height_cm = screen_h_cm * float(np.sin(tilt))
    depth_cm = screen_h_cm * float(np.cos(tilt))
    return (0.0, 0.5 * height_cm, -0.5 * depth_cm)


def resolve_scene_translation_cm(
    scene_translation: Optional[Sequence[float]] = None,
    *,
    center_scene: bool = True,
) -> Tuple[float, float, float]:
    """
    Resolve the model→SRD translation.

    - ``center_scene=True`` (default): put model ``(0,0,0)`` at the viewing
      volume center, then add ``scene_translation`` as an extra offset (cm).
    - ``center_scene=False``: use ``scene_translation`` as an absolute SRD-cm
      translation (``None`` → ``(0,0,0)``).
    """
    extra = (0.0, 0.0, 0.0)
    if scene_translation is not None:
        extra = tuple(map(float, scene_translation))
        if len(extra) != 3:
            raise ValueError("scene_translation must be a length-3 sequence")
    if center_scene:
        cx, cy, cz = default_scene_translation_cm()
        return (cx + extra[0], cy + extra[1], cz + extra[2])
    return extra


def eye_pos_cm_from_view(view: np.ndarray) -> Tuple[float, float, float]:
    """World-space camera position (cm) encoded by an OpenGL view matrix."""
    inv = np.linalg.inv(np.asarray(view, dtype=np.float64).reshape(4, 4))
    return float(inv[0, 3]), float(inv[1, 3]), float(inv[2, 3])


def configure_surface_format() -> None:
    """
    Request a Compatibility profile so pyqtgraph's legacy matrix path
    (glMatrixMode) is valid. Must run before the first GLViewWidget exists.
    """
    fmt = QtGui.QSurfaceFormat()
    fmt.setDepthBufferSize(24)
    fmt.setStencilBufferSize(8)
    fmt.setVersion(2, 1)
    try:
        fmt.setProfile(QtGui.QSurfaceFormat.OpenGLContextProfile.CompatibilityProfile)
    except AttributeError:
        pass
    QtGui.QSurfaceFormat.setDefaultFormat(fmt)


def srd_monitor_rect() -> Optional[Tuple[int, int, int, int]]:
    """SRD monitor rectangle ``(left, top, right, bottom)`` in virtual desktop px."""
    try:
        return tuple(srd.display_info()["monitor"])
    except Exception:
        return None


def pick_desktop_screen(
    app: Optional[QtWidgets.QApplication] = None,
) -> Optional["QtGui.QScreen"]:
    """
    Prefer a screen that is *not* the SRD panel (for desktop preview).

    Falls back to the primary screen when the SRD rect is unknown.
    """
    app = app or QtWidgets.QApplication.instance()
    if app is None:
        return None
    screens = list(app.screens())
    if not screens:
        return None

    srd_rect = srd_monitor_rect()
    if srd_rect is not None:
        ml, mt, mr, mb = srd_rect
        srd_center = QtCore.QPoint((ml + mr) // 2, (mt + mb) // 2)
        desktop = [scr for scr in screens if not scr.geometry().contains(srd_center)]
        if desktop:
            primary = app.primaryScreen()
            if primary in desktop:
                return primary
            return desktop[0]
    return app.primaryScreen()


def read_rgba_from_gl(width: int, height: int) -> np.ndarray:
    """
    Read the current GL framebuffer as RGBA uint8 (OpenGL row order:
    row 0 = bottom).  Submit with ``flip_y=True``.
    """
    GL.glPixelStorei(GL.GL_PACK_ALIGNMENT, 1)
    raw = GL.glReadPixels(0, 0, width, height, GL.GL_RGBA, GL.GL_UNSIGNED_BYTE)
    return np.frombuffer(raw, dtype=np.uint8).reshape(height, width, 4).copy()


# ---------------------------------------------------------------------------
# GL widget with injectable SRD cameras
# ---------------------------------------------------------------------------
class SRDGLViewWidget(gl.GLViewWidget):
    """
    ``GLViewWidget`` that can temporarily use SRD eye view/projection matrices
    instead of the interactive orbit camera.

    Use it exactly like ``pyqtgraph.opengl.GLViewWidget`` for the desktop
    preview.  While an SRD eye is being rendered, ``viewMatrix`` /
    ``projectionMatrix`` / ``cameraPosition`` / ``pixelSize`` follow the SRD
    eye, and ``width``/``height`` report the fixed eye render size.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._override_view: Optional[QtGui.QMatrix4x4] = None
        self._override_proj: Optional[QtGui.QMatrix4x4] = None
        self._srd_pixel_size: Optional[Tuple[int, int]] = None
        self._srd_eye_pos_cm: Optional[Tuple[float, float, float]] = None

    def width(self) -> int:
        if self._srd_pixel_size is not None:
            return int(self._srd_pixel_size[0])
        return int(super().width())

    def height(self) -> int:
        if self._srd_pixel_size is not None:
            return int(self._srd_pixel_size[1])
        return int(super().height())

    def deviceWidth(self) -> int:
        if self._srd_pixel_size is not None:
            return int(self._srd_pixel_size[0])
        if hasattr(super(), "deviceWidth"):
            return int(super().deviceWidth())
        dpr = (
            float(self.devicePixelRatioF())
            if hasattr(self, "devicePixelRatioF")
            else float(self.devicePixelRatio())
        )
        return max(1, int(super().width() * dpr))

    def deviceHeight(self) -> int:
        if self._srd_pixel_size is not None:
            return int(self._srd_pixel_size[1])
        if hasattr(super(), "deviceHeight"):
            return int(super().deviceHeight())
        dpr = (
            float(self.devicePixelRatioF())
            if hasattr(self, "devicePixelRatioF")
            else float(self.devicePixelRatio())
        )
        return max(1, int(super().height() * dpr))

    def getViewport(self):
        if self._srd_pixel_size is not None:
            w, h = self._srd_pixel_size
            return (0, 0, int(w), int(h))
        return super().getViewport()

    def cameraPosition(self):
        if self._srd_eye_pos_cm is not None:
            return pg.Vector(
                self._srd_eye_pos_cm[0],
                self._srd_eye_pos_cm[1],
                self._srd_eye_pos_cm[2],
            )
        return super().cameraPosition()

    def pixelSize(self, pos):
        if self._srd_eye_pos_cm is None:
            return super().pixelSize(pos)

        cam = np.asarray(self._srd_eye_pos_cm, dtype=np.float64)
        if isinstance(pos, np.ndarray):
            p = np.asarray(pos, dtype=np.float64)
            cam_b = cam.reshape((1,) * (p.ndim - 1) + (3,))
            dist = np.sqrt(((p - cam_b) ** 2).sum(axis=-1))
            dist = np.maximum(dist, 1e-3)
        else:
            try:
                dist = float((pos - pg.Vector(*self._srd_eye_pos_cm)).length())
            except Exception:
                dist = float(np.linalg.norm(cam))
            dist = max(dist, 1e-3)

        fov = float(self.opts.get("fov", 40.0))
        x_dist = dist * 2.0 * math.tan(math.radians(0.5 * fov))
        return x_dist / float(max(1, self.width()))

    def viewMatrix(self):
        if self._override_view is not None:
            return QtGui.QMatrix4x4(self._override_view)
        return super().viewMatrix()

    def projectionMatrix(self, region=None, viewport=None, *args, **kwargs):
        if self._override_proj is not None:
            return QtGui.QMatrix4x4(self._override_proj)

        if viewport is None and not args:
            try:
                return super().projectionMatrix(region)
            except TypeError:
                vp = region if region is not None else self.getViewport()
                return super().projectionMatrix(region, vp)

        if viewport is None and args:
            viewport = args[0]

        try:
            return super().projectionMatrix(region, viewport)
        except TypeError:
            return super().projectionMatrix(region)

    def set_srd_cameras(
        self,
        view: Optional[np.ndarray],
        proj: Optional[np.ndarray],
        eye_pos_cm: Optional[Sequence[float]] = None,
    ) -> None:
        self._override_view = None if view is None else np_to_qmatrix(view)
        self._override_proj = None if proj is None else np_to_qmatrix(proj)
        if eye_pos_cm is None:
            self._srd_eye_pos_cm = None
        else:
            self._srd_eye_pos_cm = (
                float(eye_pos_cm[0]),
                float(eye_pos_cm[1]),
                float(eye_pos_cm[2]),
            )

    def clear_srd_cameras(self) -> None:
        self._override_view = None
        self._override_proj = None
        self._srd_eye_pos_cm = None

    def paint_frame(self, region, viewport=None):
        """Call paint() / paintGL() across pyqtgraph versions."""
        if viewport is None:
            viewport = region
        paint = getattr(self, "paint", None)
        if callable(paint):
            try:
                paint(region=region, viewport=viewport)
                return
            except TypeError:
                try:
                    paint(region=region)
                    return
                except TypeError:
                    pass
        try:
            self.paintGL(region=region, viewport=viewport)
        except TypeError:
            try:
                self.paintGL(region=region)
            except TypeError:
                self.paintGL()


# ---------------------------------------------------------------------------
# Stereo presenter
# ---------------------------------------------------------------------------
class StereoPresenter:
    """
    Render an ``SRDGLViewWidget`` scene for both SRD eyes and submit RGBA.

    The Qt widget is a normal interactive orbit preview.  While presenting,
    world scale (units / magnification) is applied and — with
    ``follow_preview_camera=True`` (default) — the preview orbit rotation and
    pan are applied on the SRD as well.  Wheel zoom affects only the desktop
    preview distance; SRD object scale stays fixed.

    Prefer :func:`create_stereo_view` to build the widget + presenter together.
    Call :meth:`shutdown` once on exit (idempotent; releases the offscreen FBO
    before tearing down the native session when this presenter owns it).
    """

    def __init__(
        self,
        view: SRDGLViewWidget,
        *,
        units: str = "mm",
        display_magnification: float = 15.0,
        world_scale: Optional[float] = None,
        scene_translation: Optional[Sequence[float]] = None,
        center_scene: bool = True,
        follow_preview_camera: bool = True,
        near_z: float = 1.0,
        far_z: float = 1000.0,
        render_scale: Optional[float] = 0.5,
        show_preview: bool = True,
        dll_path: Optional[Union[str, Path]] = None,
        init_session: bool = False,
        owns_session: Optional[bool] = None,
    ):
        self.view = view
        self.dll_path = dll_path
        self.units = units
        self.display_magnification = float(display_magnification)
        self.world_scale = resolve_world_scale(
            units=units,
            display_magnification=display_magnification,
            world_scale=world_scale,
        )
        self._scene_translation_arg = scene_translation
        self.center_scene = bool(center_scene)
        self.follow_preview_camera = bool(follow_preview_camera)
        self.near_z = float(near_z)
        self.far_z = float(far_z)
        self.render_scale = render_scale
        self.show_preview = bool(show_preview)
        self._preview_fullscreen = render_scale is None
        self._preview_fullscreen_applied = False

        self.eye_w = 0
        self.eye_h = 0
        self.render_w = 0
        self.render_h = 0
        self.scene_translation = (0.0, 0.0, 0.0)
        self._world_matrix = np.eye(4, dtype=np.float32)
        self._srd_ready = False
        self._gl_ready = False
        self._owns_session = False
        self._scatter_size_backup = []
        self._saved_fov = None
        self._srd_fbo = None
        self._srd_fbo_size = (0, 0)
        self._initial_present_scheduled = False

        if init_session:
            self.start_session()
        elif srd.is_initialized():
            self.bind_session(owns_session=bool(owns_session) if owns_session is not None else False)

    @property
    def ready(self) -> bool:
        """True while the SRD session is bound and the window has not closed."""
        return bool(self._srd_ready)

    @property
    def owns_session(self) -> bool:
        """If True, :meth:`shutdown` will call ``srd.shutdown()``."""
        return bool(self._owns_session)

    @property
    def preview_fullscreen(self) -> bool:
        """True when ``render_scale is None`` (full-eye FBO + desktop fullscreen)."""
        return bool(self._preview_fullscreen)

    def start_session(self) -> None:
        """Load the DLL and start the SRD session if needed, then bind."""
        already = srd.is_initialized()
        if not already:
            # init() loads the DLL, mutes native prints, and sets log level.
            if not srd.init(self.dll_path, mute_native_prints=True):
                raise RuntimeError(f"SRD unavailable: {srd.last_error()}")
            self._owns_session = True
        self.bind_session(owns_session=self._owns_session or not already)

    def bind_session(self, *, owns_session: Optional[bool] = None) -> None:
        """
        Bind eye resolution / world transform to an already-initialized session.

        Use this when something else called ``srd.init()``.  Pass
        ``owns_session=True`` only if this presenter should tear the session
        down in :meth:`shutdown`.
        """
        if not srd.is_initialized():
            raise RuntimeError("SRD session is not initialized; call start_session()")
        if owns_session is not None:
            self._owns_session = bool(owns_session)
        self.eye_w, self.eye_h = srd.eye_resolution()
        if self.render_scale is None:
            scale = 1.0
        else:
            scale = max(0.05, min(float(self.render_scale), 1.0))
        self.render_w = max(64, int(self.eye_w * scale))
        self.render_h = max(64, int(self.eye_h * scale))
        self.scene_translation = resolve_scene_translation_cm(
            self._scene_translation_arg,
            center_scene=self.center_scene,
        )
        self._world_matrix = make_world_matrix(
            abs(float(self.world_scale)), self.scene_translation
        )
        self._srd_ready = True
        self._gl_ready = False

    # Back-compat alias for earlier private name.
    def _bind_to_session(self) -> None:
        self.bind_session()

    def _release_gl_resources(self) -> None:
        """Destroy the offscreen FBO while the Qt GL context is current."""
        if self._srd_fbo is None and self._srd_fbo_size == (0, 0):
            return
        try:
            if self.view is not None:
                try:
                    if self.view.isValid():
                        self.view.makeCurrent()
                except Exception:
                    pass
            self._srd_fbo = None
            self._srd_fbo_size = (0, 0)
            if self.view is not None:
                try:
                    self.view.doneCurrent()
                except Exception:
                    pass
        except Exception:
            self._srd_fbo = None
            self._srd_fbo_size = (0, 0)

    def shutdown(self, *, close_session: Optional[bool] = None) -> None:
        """
        Release GL resources and optionally shut down the native SRD session.

        Idempotent.  By default closes the session only when this presenter
        owns it (``start_session`` / ``init_session=True``).  Pass
        ``close_session=True/False`` to override.
        """
        self._srd_ready = False
        self._gl_ready = False
        self._release_gl_resources()
        should_close = self._owns_session if close_session is None else bool(close_session)
        if should_close and srd.is_initialized():
            srd.shutdown()
        self._owns_session = False

    def set_world_transform(
        self,
        scale: Optional[float] = None,
        translation: Optional[Sequence[float]] = None,
        units: Optional[str] = None,
        display_magnification: Optional[float] = None,
        center_scene: Optional[bool] = None,
    ) -> None:
        if units is not None:
            self.units = units
        if display_magnification is not None:
            self.display_magnification = float(display_magnification)
        if scale is not None:
            self.world_scale = float(scale)
        elif units is not None or display_magnification is not None:
            self.world_scale = resolve_world_scale(
                units=self.units,
                display_magnification=self.display_magnification,
                world_scale=None,
            )
        if center_scene is not None:
            self.center_scene = bool(center_scene)
        if translation is not None:
            self._scene_translation_arg = tuple(map(float, translation))
        if translation is not None or center_scene is not None:
            self.scene_translation = resolve_scene_translation_cm(
                self._scene_translation_arg,
                center_scene=self.center_scene,
            )
        self._world_matrix = make_world_matrix(
            abs(float(self.world_scale)), self.scene_translation
        )

    def ensure_gl_ready(self) -> bool:
        """Make the Qt GL context current; return False until the widget is valid."""
        if self.view is None:
            return False
        if self._gl_ready and self.view.isValid():
            self.view.makeCurrent()
            return True
        try:
            _ = self.view.winId()
        except Exception:
            pass
        app = QtWidgets.QApplication.instance()
        if app is not None:
            app.processEvents()
        try:
            self.view.makeCurrent()
        except Exception:
            return False
        if not self.view.isValid():
            return False
        try:
            self.view.makeCurrent()
            if hasattr(self.view, "defaultFramebufferObject"):
                _ = self.view.defaultFramebufferObject()
        except Exception:
            return False
        self._gl_ready = True
        return True

    # Back-compat alias.
    def _ensure_gl_ready(self) -> bool:
        return self.ensure_gl_ready()

    def apply_desktop_preview(self, *, fullscreen: Optional[bool] = None) -> bool:
        """
        Place the preview on a non-SRD desktop screen.

        When ``fullscreen`` is True (default if ``render_scale is None``),
        show the widget full-screen on that screen.  Returns True if applied.
        """
        if not self.show_preview or self.view is None:
            return False
        want_fs = self._preview_fullscreen if fullscreen is None else bool(fullscreen)
        if want_fs and self._preview_fullscreen_applied:
            return True
        screen = pick_desktop_screen()
        if screen is not None:
            geo = screen.geometry()
            try:
                handle = self.view.windowHandle()
                if handle is not None:
                    handle.setScreen(screen)
            except Exception:
                pass
            self.view.setGeometry(geo)
        if want_fs:
            self.view.showFullScreen()
            self._preview_fullscreen_applied = True
        elif not self.view.isVisible():
            self.view.show()
        return True

    def schedule_present(self, delay_ms: int = 0) -> None:
        """
        Retry :meth:`present` until the Qt GL context is ready.

        Useful right after ``show()`` / fullscreen, when the first present
        would otherwise fail because the widget is not yet valid.
        """
        if self._initial_present_scheduled and delay_ms == 0:
            return
        self._initial_present_scheduled = True

        def _try() -> None:
            try:
                if not self._srd_ready:
                    return
                if not self.ensure_gl_ready():
                    QtCore.QTimer.singleShot(50, _try)
                    return
                self.present()
            except Exception as exc:
                print(f"StereoPresenter schedule_present failed: {exc}")

        QtCore.QTimer.singleShot(max(0, int(delay_ms)), _try)

    def present_or_schedule(self, delay_ms: int = 0) -> bool:
        """
        Present immediately when the GL context is ready; otherwise schedule.

        Returns True only when a frame was submitted in this call.  Host loops
        that build the scene before the first paint (common in data-proc
        plotters) should prefer this over bare :meth:`present`.
        """
        if not self._srd_ready or self.view is None:
            return False
        if self.ensure_gl_ready():
            return self.present()
        self.schedule_present(delay_ms)
        return False

    def _iter_graphics_items(self):
        def walk(item):
            yield item
            for child in item.childItems():
                yield from walk(child)

        for top in list(getattr(self.view, "items", [])):
            yield from walk(top)

    def _ensure_srd_fbo(self):
        w, h = int(self.render_w), int(self.render_h)
        if (
            self._srd_fbo is not None
            and self._srd_fbo_size == (w, h)
            and self._srd_fbo.isValid()
        ):
            return self._srd_fbo

        fmt = QtOpenGL.QOpenGLFramebufferObjectFormat()
        fmt.setAttachment(QtOpenGL.QOpenGLFramebufferObject.Attachment.CombinedDepthStencil)
        fmt.setSamples(0)
        self._srd_fbo = QtOpenGL.QOpenGLFramebufferObject(w, h, fmt)
        if not self._srd_fbo.isValid():
            raise RuntimeError("Failed to create SRD offscreen framebuffer")
        self._srd_fbo_size = (w, h)
        return self._srd_fbo

    def _scatter_pixel_sizes(
        self,
        item: "gl.GLScatterPlotItem",
        eye_pos_cm: Sequence[float],
        fov_deg: float,
        width_px: int,
    ) -> np.ndarray:
        pos = getattr(item, "pos", None)
        if pos is None:
            return np.asarray([1.0], dtype=np.float32)

        pos = np.asarray(pos, dtype=np.float64)
        if pos.ndim != 2 or pos.shape[1] != 3:
            pos = pos.reshape(-1, 3)

        s = abs(float(self.world_scale))
        t = np.asarray(self.scene_translation, dtype=np.float64).reshape(1, 3)
        p_cm = pos * s + t
        eye = np.asarray(eye_pos_cm, dtype=np.float64).reshape(1, 3)
        dist = np.linalg.norm(p_cm - eye, axis=1)
        dist = np.maximum(dist, 1e-3)

        px_world = dist * 2.0 * math.tan(math.radians(0.5 * float(fov_deg))) / float(
            max(1, width_px)
        )

        size = item.size
        if isinstance(size, np.ndarray):
            size_cm = np.asarray(size, dtype=np.float64).reshape(-1) * s
            if size_cm.size == 1:
                size_cm = np.full(pos.shape[0], float(size_cm[0]), dtype=np.float64)
            elif size_cm.size != pos.shape[0]:
                size_cm = np.full(pos.shape[0], float(size_cm[0]), dtype=np.float64)
        else:
            size_cm = np.full(pos.shape[0], float(size) * s, dtype=np.float64)

        pix = size_cm / np.maximum(px_world, 1e-12)
        return np.clip(pix, 0.5, float(max(1, width_px))).astype(np.float32)

    def _begin_srd_scatter_fix(
        self,
        eye: int,
        eye_pos_cm: Sequence[float],
        width_px: int,
    ) -> None:
        self._saved_fov = self.view.opts.get("fov")
        try:
            fov = float(srd.projection_fov_deg(eye))
        except Exception:
            fov = float(self.view.opts.get("fov", 40.0))
        self.view.opts["fov"] = fov

        self._scatter_size_backup = []
        for item in self._iter_graphics_items():
            if not isinstance(item, gl.GLScatterPlotItem):
                continue
            if getattr(item, "pxMode", True):
                continue
            old_size = item.size
            old_px = bool(item.pxMode)
            try:
                pix = self._scatter_pixel_sizes(item, eye_pos_cm, fov, width_px)
            except Exception as exc:
                print(f"SRD scatter size skip: {exc}")
                continue
            self._scatter_size_backup.append((item, old_size, old_px))
            item.pxMode = True
            item.size = pix
            try:
                item.setData(size=pix, pxMode=True)
            except Exception:
                pass

    def _end_srd_scatter_fix(self) -> None:
        if self._saved_fov is not None:
            self.view.opts["fov"] = self._saved_fov
            self._saved_fov = None
        for item, size, px_mode in self._scatter_size_backup:
            item.size = size
            item.pxMode = px_mode
            try:
                item.setData(size=size, pxMode=px_mode)
            except Exception:
                pass
        self._scatter_size_backup = []

    def _eye_matrices(
        self, eye: int
    ) -> Tuple[np.ndarray, np.ndarray, Tuple[float, float, float]]:
        view_eye = np.asarray(srd.view_matrix(eye), dtype=np.float32)
        eye_pos_cm = eye_pos_cm_from_view(view_eye)
        world = np.asarray(self._world_matrix, dtype=np.float32).reshape(4, 4)

        if self.follow_preview_camera and self.view is not None:
            orbit = preview_orbit_matrix(self.view)
            view = view_eye @ world @ orbit
        else:
            view = view_eye @ world

        proj = srd.projection_matrix(eye, self.near_z, self.far_z)
        return view, proj, eye_pos_cm

    def _render_eye_rgba(self, eye: int) -> np.ndarray:
        view, proj, eye_pos_cm = self._eye_matrices(eye)
        vw, vh = int(self.render_w), int(self.render_h)
        self.view.set_srd_cameras(view, proj, eye_pos_cm=eye_pos_cm)
        self.view._srd_pixel_size = (vw, vh)
        self._begin_srd_scatter_fix(eye, eye_pos_cm, vw)
        prev_fbo = None
        try:
            self.view.makeCurrent()
            fbo = self._ensure_srd_fbo()
            try:
                prev_fbo = GL.glGetIntegerv(GL.GL_FRAMEBUFFER_BINDING)
            except Exception:
                prev_fbo = None

            if not fbo.bind():
                raise RuntimeError("SRD FBO bind failed")

            GL.glViewport(0, 0, vw, vh)
            region = (0, 0, vw, vh)
            self.view.paint_frame(region, region)
            GL.glFinish()
            rgba = read_rgba_from_gl(vw, vh)
        finally:
            try:
                if self._srd_fbo is not None:
                    self._srd_fbo.release()
            except Exception:
                pass
            if prev_fbo is not None:
                try:
                    GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, int(prev_fbo))
                except Exception:
                    pass
            self.view._srd_pixel_size = None
            self._end_srd_scatter_fix()
            self.view.clear_srd_cameras()
        return rgba

    def present(self) -> bool:
        """
        Render left/right eyes and submit to the SRD.

        Returns False if the SRD window was closed or the bridge is not ready.
        """
        if not self._srd_ready or self.view is None:
            return False
        if not srd.poll_events():
            self._srd_ready = False
            return False
        if not self.ensure_gl_ready():
            return False

        try:
            srd.update_tracking()
        except RuntimeError:
            pass

        try:
            left = self._render_eye_rgba(srd.EYE_LEFT)
            right = self._render_eye_rgba(srd.EYE_RIGHT)
            srd.submit_stereo(left, right, flip_y=True)
        except Exception as exc:
            print(f"StereoPresenter present skipped: {exc}")
            try:
                self.view._srd_pixel_size = None
                self.view.clear_srd_cameras()
                self._end_srd_scatter_fix()
            except Exception:
                pass
            return False

        if self.show_preview:
            self.view.update()
        return True


def create_stereo_view(
    *,
    title: str = "SRD GL Preview",
    units: str = "mm",
    display_magnification: float = 15.0,
    world_scale: Optional[float] = None,
    scene_translation: Optional[Sequence[float]] = None,
    center_scene: bool = True,
    follow_preview_camera: bool = True,
    near_z: float = 1.0,
    far_z: float = 1000.0,
    render_scale: Optional[float] = 0.5,
    show_preview: bool = True,
    dll_path: Optional[Union[str, Path]] = None,
    init_session: bool = True,
    camera_distance: float = 60.0,
    camera_elevation: float = 20.0,
    camera_azimuth: float = 45.0,
    background: str = "k",
) -> Tuple[SRDGLViewWidget, StereoPresenter]:
    """
    Build a configured ``SRDGLViewWidget`` + ``StereoPresenter``.

    ``render_scale=None`` means full eye resolution for stereo FBOs and a
    full-screen desktop preview (call ``presenter.apply_desktop_preview()``
    after the Qt event loop can place windows, e.g. from a zero-delay timer).

    When ``init_session=True`` (default), starts the SRD session before sizing
    the widget.  Pass ``False`` to defer to ``presenter.start_session()``
    (used by ``SRDAppAbstract.onStart``).

    Returns ``(win, presenter)``.  Call ``presenter.shutdown()`` on exit.
    """
    configure_surface_format()
    preview_fullscreen = render_scale is None

    owns = False
    if init_session:
        already = srd.is_initialized()
        if not already:
            if not srd.init(dll_path, mute_native_prints=True):
                raise RuntimeError(f"SRD unavailable: {srd.last_error()}")
            owns = True

    render_w, render_h = 960, 540
    if srd.is_initialized():
        eye_w, eye_h = srd.eye_resolution()
        if render_scale is None:
            scale = 1.0
        else:
            scale = max(0.05, min(float(render_scale), 1.0))
        render_w = max(64, int(eye_w * scale))
        render_h = max(64, int(eye_h * scale))

    win = SRDGLViewWidget()
    win.setWindowTitle(title)
    if preview_fullscreen and show_preview:
        win.setMinimumSize(64, 64)
    else:
        win.resize(render_w, render_h)
        win.setMinimumSize(render_w, render_h)
    if not show_preview:
        win.setAttribute(QtCore.Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    win.setCameraPosition(
        distance=camera_distance,
        elevation=camera_elevation,
        azimuth=camera_azimuth,
    )
    win.opts["center"] = pg.Vector(0, 0, 0)
    win.opts["fov"] = 30
    win.setBackgroundColor(background)

    presenter = StereoPresenter(
        win,
        units=units,
        display_magnification=display_magnification,
        world_scale=world_scale,
        scene_translation=scene_translation,
        center_scene=center_scene,
        follow_preview_camera=follow_preview_camera,
        near_z=near_z,
        far_z=far_z,
        render_scale=render_scale,
        show_preview=show_preview,
        dll_path=dll_path,
        init_session=False,
        owns_session=owns if srd.is_initialized() else None,
    )
    if srd.is_initialized() and not presenter.ready:
        presenter.bind_session(owns_session=owns)
    elif owns:
        presenter._owns_session = True
    return win, presenter


# ---------------------------------------------------------------------------
# Lightweight QtApp
# ---------------------------------------------------------------------------
class SRDAppAbstract(QtCore.QObject):
    """
    Owns an ``SRDGLViewWidget`` + ``StereoPresenter``, forwards Qt key events,
    and gives subclasses a ``_setupWindow()`` hook.

    Subclasses should:
      - override ``_setupWindow()`` to add items to ``self.win`` and start timers,
      - call ``self.present_to_srd()`` once per frame,
      - override ``keyPressEvent`` for key handling.
    """

    def __init__(
        self,
        *,
        units: str = "mm",
        display_magnification: float = 10.0,
        follow_preview_camera: bool = True,
        render_scale: float | None = 0.5,
        show_preview: bool = True,
        world_scale: float | None = None,
        scene_translation=None,
        center_scene: bool = True,
        near_z: float = 1.0,
        far_z: float = 1000.0,
        dll_path=None,
    ):
        super().__init__()
        self.units = units
        self.display_magnification = float(display_magnification)
        self.follow_preview_camera = follow_preview_camera
        self.render_scale = render_scale
        self.show_preview = show_preview

        self.win, self.presenter = create_stereo_view(
            units=units,
            display_magnification=display_magnification,
            world_scale=world_scale,
            scene_translation=scene_translation,
            center_scene=center_scene,
            follow_preview_camera=follow_preview_camera,
            near_z=near_z,
            far_z=far_z,
            render_scale=render_scale,
            show_preview=show_preview,
            dll_path=dll_path,
            init_session=False,
        )
        self.win.keyPressEvent = self.keyPressEvent

    def onStart(self) -> None:
        """Start (or bind to) the SRD session, then build the scene."""
        self.presenter.start_session()
        self.world_scale = self.presenter.world_scale
        self.scene_translation = self.presenter.scene_translation
        self.center_scene = self.presenter.center_scene
        if self.presenter.preview_fullscreen and self.show_preview:
            QtCore.QTimer.singleShot(0, self.presenter.apply_desktop_preview)
            QtCore.QTimer.singleShot(100, self.presenter.apply_desktop_preview)
        self._setupWindow()
        self.presenter.schedule_present(0)

    def onExit(self) -> None:
        if self.presenter is not None:
            self.presenter.shutdown()

    def present_to_srd(self) -> bool:
        return self.presenter.present()

    def _setupWindow(self) -> None:
        raise NotImplementedError

    def keyPressEvent(self, ev) -> None:
        pass

    def set_world_transform(
        self,
        scale: Optional[float] = None,
        translation: Optional[Sequence[float]] = None,
        units: Optional[str] = None,
        display_magnification: Optional[float] = None,
        center_scene: Optional[bool] = None,
    ) -> None:
        self.presenter.set_world_transform(
            scale=scale,
            translation=translation,
            units=units,
            display_magnification=display_magnification,
            center_scene=center_scene,
        )
        self.units = self.presenter.units
        self.display_magnification = self.presenter.display_magnification
        self.world_scale = self.presenter.world_scale
        self.scene_translation = self.presenter.scene_translation
        self.center_scene = self.presenter.center_scene