import asyncio
import logging
import math
import threading
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Optional, List, Dict, Any, Tuple
from zoneinfo import ZoneInfo
from PIL import Image, ImageDraw, ImageFont
from app.config import settings
from app.services.aircraft_icons import aircraft_icon_polygon
from app.services.geocalc import convert_distance, convert_altitude, convert_speed, format_heading
from app.services.logo_manager import logo_manager
from app.services.route_service import route_service
from hardware.led_config import calculate_matrix_dimensions

logger = logging.getLogger(__name__)


@dataclass
class RenderContext:
    aircraft: Optional[Any] = None
    enriched: Optional[Dict[str, Any]] = None
    user_config: Optional[Any] = None
    is_idle: bool = False
    cycle_index: int = 0
    total_cycles: int = 1
    route: Optional[Any] = None
    all_routes: Optional[Dict[str, Any]] = None
    is_interesting: bool = False
    interest_reason: Optional[str] = None


class DisplayEngine:
    """Renders configured layouts to the LED matrix."""

    def __init__(self):
        self._running = False
        self._task: Optional[asyncio.Task] = None
        self._current_layout: Optional[Any] = None
        self._idle_layout: Optional[Any] = None
        self._framebuffer: Optional[Image.Image] = None
        self._font_cache: Dict[Tuple[str, int], ImageFont.FreeTypeFont] = {}
        self._image_cache: Dict[str, Image.Image] = {}
        try:
            self.width, self.height = calculate_matrix_dimensions(
                settings.led_matrix_rows,
                settings.led_matrix_cols,
                settings.led_matrix_chain,
                settings.led_matrix_parallel,
                settings.led_matrix_pixel_mapper,
            )
        except ValueError as exc:
            logger.warning(
                "Invalid LED matrix dimension config (%s). Falling back to raw chain size.",
                exc,
            )
            self.width = settings.led_matrix_cols * settings.led_matrix_chain
            self.height = settings.led_matrix_rows * settings.led_matrix_parallel
        self._matrix = None
        self._lock = threading.Lock()
        self._last_render = datetime.utcnow()
        self._cycle_index = 0
        self._cycle_time = datetime.utcnow()
        self._layout_index = 0
        self._layout_time = datetime.utcnow()
        self._proximity_focused = False
        self._playlist_layouts: List[Any] = []
        self._focus_layout: Optional[Any] = None
        self._interesting_layout: Optional[Any] = None
        self._interesting_hex: Optional[str] = None
        self._interesting_since: Optional[datetime] = None
        self._layout_rotation_enabled = False
        self._weather_layout: Optional[Any] = None
        self._idle_index = 0
        self._idle_time = datetime.utcnow()
        self._preview_layout: Optional[Any] = None
        self._test_color: Optional[Tuple[int, int, int]] = None
        self._brightness = settings.led_matrix_brightness
        self._night_mode_active = False
        self._sleep_active = False

        from hardware import create_matrix
        self._matrix = create_matrix(self.width, self.height)
        self.width = getattr(self._matrix, "width", self.width)
        self.height = getattr(self._matrix, "height", self.height)

    async def start(self):
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._render_loop())
        logger.info("Display engine started")

    async def stop(self):
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        logger.info("Display engine stopped")

    def set_layout(
        self,
        layout: Optional[Any],
        idle_layout: Optional[Any] = None,
        focus_layout: Optional[Any] = None,
        playlist: Optional[List[Any]] = None,
        rotation_enabled: bool = False,
        interesting_layout: Optional[Any] = None,
        weather_layout: Optional[Any] = None,
    ):
        self._current_layout = layout
        self._idle_layout = idle_layout
        self._focus_layout = focus_layout
        self._interesting_layout = interesting_layout
        self._weather_layout = weather_layout
        self._playlist_layouts = list(playlist or [])
        self._layout_rotation_enabled = bool(rotation_enabled)
        if self._layout_index and self._playlist_layouts:
            self._layout_index %= max(1, len(self._playlist_layouts))

    def set_preview_layout(self, layout: Optional[Any]) -> None:
        """Temporarily force a designer draft onto the matrix without DB save.

        When set, this layout is used for every frame (idle and aircraft) until
        cleared. Idle/focus/playlist configuration is left intact.
        """
        self._preview_layout = layout

    def get_preview_layout(self) -> Optional[Any]:
        return self._preview_layout

    async def _render_loop(self):
        while self._running:
            try:
                await self._render_frame()
                await asyncio.sleep(1 / 30)  # 30 FPS
            except Exception as e:
                logger.error(f"Render error: {e}")
                await asyncio.sleep(1)

    def _layout_list_prefetch_count(self, layout: Any) -> int:
        """How many nearby routes to pre-fetch for aircraft_list elements."""
        if not layout or not getattr(layout, "elements", None):
            return 0
        max_rows = 0
        for element in layout.elements:
            if getattr(element, "element_type", None) != "aircraft_list":
                continue
            extra = getattr(element, "extra", None) or {}
            if isinstance(extra, dict):
                rows = int(extra.get("max_rows", 5) or 5)
            else:
                rows = 5
            max_rows = max(max_rows, rows)
        return max_rows

    def _resolve_aircraft_layout(
        self,
        user_config: Any,
        focused: bool,
        interesting: bool = False,
    ) -> Optional[Any]:
        from app.services.display_selection import select_layout_index

        if interesting and self._interesting_layout is not None:
            self._layout_time = datetime.utcnow()
            return self._interesting_layout

        if focused and self._focus_layout is not None:
            # Freeze layout rotation clock while using a dedicated focus layout.
            self._layout_time = datetime.utcnow()
            return self._focus_layout

        rotation_enabled = bool(
            self._layout_rotation_enabled
            or (user_config and getattr(user_config, "layout_rotation_enabled", False))
        )
        playlist = self._playlist_layouts
        freeze_rotation = focused or interesting
        if rotation_enabled and playlist and freeze_rotation:
            # Pause layout rotation while proximity/interesting focused.
            self._layout_time = datetime.utcnow()
            idx = self._layout_index % len(playlist)
            return playlist[idx]

        if rotation_enabled and playlist and not freeze_rotation:
            interval = 30
            if user_config is not None:
                interval = int(getattr(user_config, "layout_rotation_interval_sec", 30) or 30)
            interval = max(5, min(interval, 600))
            advance = (datetime.utcnow() - self._layout_time).total_seconds() >= interval
            self._layout_index = select_layout_index(
                len(playlist),
                rotation_enabled=True,
                current_index=self._layout_index,
                advance=advance,
            )
            if advance:
                self._layout_time = datetime.utcnow()
            return playlist[self._layout_index]

        return self._current_layout

    def _resolve_idle_layout(self, user_config: Any) -> Optional[Any]:
        """Pick idle layout, optionally rotating scanning ↔ world weather."""
        primary = self._idle_layout or self._current_layout
        weather = self._weather_layout
        weather_enabled = True
        if user_config is not None:
            weather_enabled = bool(getattr(user_config, "idle_weather_enabled", True))

        if not weather_enabled or weather is None:
            self._idle_time = datetime.utcnow()
            return primary

        # If the configured idle layout already is the weather layout, stay on it.
        primary_id = getattr(primary, "id", None)
        weather_id = getattr(weather, "id", None)
        if primary is not None and weather is not None and primary_id is not None and primary_id == weather_id:
            return weather
        if primary is weather:
            return weather

        # Alternate between primary idle (e.g. Scanning) and World Weather.
        candidates = [lay for lay in (primary, weather) if lay is not None]
        # De-dupe by id when possible
        seen = set()
        unique: List[Any] = []
        for lay in candidates:
            key = getattr(lay, "id", id(lay))
            if key in seen:
                continue
            seen.add(key)
            unique.append(lay)
        if len(unique) <= 1:
            return unique[0] if unique else primary

        interval = 15
        if user_config is not None:
            interval = int(getattr(user_config, "idle_rotation_interval_sec", 15) or 15)
        interval = max(5, min(interval, 600))
        now = datetime.utcnow()
        if (now - self._idle_time).total_seconds() >= interval:
            self._idle_index = (self._idle_index + 1) % len(unique)
            self._idle_time = now
        return unique[self._idle_index % len(unique)]

    async def _render_frame(self):
        from app.services.adsb_receiver import receiver
        from app.services.aircraft_db import db
        from app.api.config import get_user_config_sync
        from app.services.display_selection import FOCUS_POOL_CAP, select_aircraft

        # Test pattern takes precedence over normal rendering
        if self._test_color is not None:
            img = Image.new("RGB", (self.width, self.height), self._test_color)
            self._output_to_matrix(img)
            return

        user_config = get_user_config_sync()

        # Night mode handling: dim or sleep the display during configured hours.
        if self._handle_night_mode(user_config):
            return

        cycle_count = 3
        if user_config is not None:
            cycle_count = int(getattr(user_config, "cycle_count", 3) or 3)
        cycle_count = max(1, min(cycle_count, 10))

        focus_pool = receiver.get_closest(n=max(cycle_count, FOCUS_POOL_CAP))
        is_idle = len(focus_pool) == 0

        if is_idle:
            self._proximity_focused = False
            self._interesting_hex = None
            self._interesting_since = None
            layout = self._preview_layout or self._resolve_idle_layout(user_config)
            ctx = RenderContext(
                aircraft=None,
                enriched=None,
                user_config=user_config,
                is_idle=True,
            )
        else:
            cycle_interval = user_config.cycle_interval_sec if user_config else 5
            mode = user_config.display_mode if user_config else "closest"
            proximity_enabled = bool(
                user_config and getattr(user_config, "proximity_focus_enabled", False)
            )
            proximity_km = float(
                getattr(user_config, "proximity_focus_km", 3.0) if user_config else 3.0
            )
            interesting_enabled = bool(
                user_config is None
                or getattr(user_config, "interesting_alerts_enabled", True)
            )
            hold_sec = int(
                getattr(user_config, "interesting_hold_sec", 8) if user_config else 8
            )
            hold_sec = max(1, min(hold_sec, 120))
            rare_sightings = int(
                getattr(user_config, "interesting_rare_sightings", 3) if user_config else 3
            )
            absent_days = int(
                getattr(user_config, "interesting_absent_days", 30) if user_config else 30
            )
            warmup_days = int(
                getattr(user_config, "interesting_warmup_days", 45) if user_config else 45
            )

            interest_by_hex: Dict[str, Any] = {}
            if interesting_enabled:
                from app.services.aircraft_interest import score_aircraft
                from app.services.sighting_history import sighting_history

                baseline = sighting_history.baseline
                for ac in focus_pool:
                    hex_code = (ac.hex_code or "").upper()
                    interest_by_hex[hex_code] = score_aircraft(
                        hex_code=hex_code,
                        squawk=ac.squawk,
                        distance_km=ac.distance_km,
                        history=sighting_history.get_snapshot(hex_code),
                        baseline=baseline,
                        rare_sightings=rare_sightings,
                        absent_days=absent_days,
                        warmup_days=warmup_days,
                    )

            now = datetime.utcnow()
            hold_active = False
            if self._interesting_hex and self._interesting_since is not None:
                hold_active = (now - self._interesting_since).total_seconds() < hold_sec

            was_focused = self._proximity_focused
            freeze_cycle = was_focused or hold_active or bool(self._interesting_hex)
            if not freeze_cycle:
                if (now - self._cycle_time).total_seconds() >= cycle_interval:
                    self._cycle_index = (self._cycle_index + 1) % max(1, min(cycle_count, len(focus_pool)))
                    self._cycle_time = now
            else:
                # Freeze cycle clock while proximity/interesting so release does not jump.
                self._cycle_time = now

            selection = select_aircraft(
                focus_pool,
                display_mode=mode,
                cycle_count=cycle_count,
                cycle_index=self._cycle_index,
                proximity_enabled=proximity_enabled,
                proximity_km=proximity_km,
                currently_focused=was_focused,
                interesting_enabled=interesting_enabled,
                interest_by_hex=interest_by_hex,
                currently_interesting_hex=self._interesting_hex,
                interesting_hold_active=hold_active,
            )
            self._proximity_focused = selection.focused
            if selection.mode == "cycle":
                self._cycle_index = selection.cycle_index

            if selection.interesting and selection.aircraft is not None:
                hex_code = (selection.aircraft.hex_code or "").upper()
                if hex_code != self._interesting_hex:
                    self._interesting_hex = hex_code
                    self._interesting_since = now
            else:
                self._interesting_hex = None
                self._interesting_since = None

            aircraft = selection.aircraft
            if aircraft is None:
                return

            layout = self._preview_layout or self._resolve_aircraft_layout(
                user_config,
                selection.focused,
                interesting=selection.interesting,
            )
            if not layout:
                return

            enriched = await db.enrich(aircraft.hex_code, callsign=aircraft.callsign)
            route = (
                await route_service.lookup(
                    aircraft.callsign,
                    registration=enriched.get("registration"),
                    hex_code=aircraft.hex_code,
                )
                if aircraft.callsign
                else None
            )

            # Pre-fetch routes only when the layout has an aircraft_list (or cycle needs them).
            all_routes: Dict[str, Any] = {}
            if route and aircraft.callsign:
                all_routes[aircraft.callsign] = route
            list_rows = self._layout_list_prefetch_count(layout)
            prefetch_n = list_rows if list_rows > 0 else 0
            if prefetch_n > 0:
                for ac in focus_pool[:prefetch_n]:
                    if not ac.callsign or ac.callsign in all_routes:
                        continue
                    extra = await db.enrich(ac.hex_code, callsign=ac.callsign)
                    r = await route_service.lookup(
                        ac.callsign,
                        registration=extra.get("registration"),
                        hex_code=ac.hex_code,
                    )
                    if r:
                        all_routes[ac.callsign] = r

            total_cycles = min(cycle_count, len(focus_pool))
            ctx = RenderContext(
                aircraft=aircraft,
                enriched=enriched,
                user_config=user_config,
                is_idle=False,
                cycle_index=selection.cycle_index,
                total_cycles=max(1, total_cycles),
                route=route,
                all_routes=all_routes,
                is_interesting=selection.interesting,
                interest_reason=selection.interest_reason,
            )

        if layout:
            img = self._render_layout(layout, ctx)
            if getattr(ctx, "is_interesting", False):
                self._draw_interesting_border(img, ctx)
            # Offload the matrix output to a thread so a slow/blocking panel
            # (or no panel connected) doesn't starve the asyncio event loop.
            await asyncio.to_thread(self._output_to_matrix, img)

    def _render_layout(self, layout: Any, ctx: RenderContext) -> Image.Image:
        img = Image.new("RGB", (layout.width, layout.height), (0, 0, 0))
        draw = ImageDraw.Draw(img)

        for element in sorted(layout.elements, key=lambda e: e.z_index):
            try:
                self._render_element(draw, img, element, ctx)
            except Exception as e:
                logger.debug(f"Element render error: {e}")

        # Scale to actual LED matrix size if different
        if (layout.width, layout.height) != (self.width, self.height):
            img = img.resize((self.width, self.height), Image.LANCZOS)

        return img

    def _render_element(self, draw: ImageDraw.Draw, img: Image.Image, element: Any, ctx: RenderContext):
        # Visibility check
        show_if = getattr(element, "show_if", None)
        if show_if and not self._evaluate_condition(show_if, ctx):
            return

        x, y = element.x, element.y
        w = getattr(element, "width", None) or 100
        h = getattr(element, "height", None) or 20
        color = self._parse_color(getattr(element, "color", None)) or (255, 255, 255)
        bg_color = self._parse_color(getattr(element, "bg_color", None))

        if bg_color:
            draw.rectangle([x, y, x + w, y + h], fill=bg_color)

        element_type = element.element_type
        font_family = getattr(element, "font_family", None)
        font_size = getattr(element, "font_size", None)

        if element_type == "text":
            text = getattr(element, "format_str", None) or ""
            self._draw_text(draw, x, y, w, text, color, font_family, font_size, height=h)

        elif element_type == "data_field":
            text = self._resolve_data_field(getattr(element, "data_field", None), getattr(element, "format_str", None), ctx)
            self._draw_text(draw, x, y, w, text, color, font_family, font_size, height=h)

        elif element_type == "image":
            self._draw_image(img, x, y, w, h, element, ctx)

        elif element_type == "weather_icon":
            self._draw_weather_icon(img, x, y, w, h, element, color)

        elif element_type == "shape":
            self._draw_shape(draw, x, y, w, h, element, color)

        elif element_type == "heading_arrow":
            self._draw_heading_arrow(draw, x, y, w, h, ctx, color)

        elif element_type == "vertical_rate":
            self._draw_vertical_rate(draw, x, y, w, h, element, ctx, color)

        elif element_type == "distance_bar":
            self._draw_distance_bar(draw, x, y, w, h, ctx, color)

        elif element_type == "radar":
            self._draw_radar(draw, img, element, ctx)

        elif element_type == "radar_blip":
            self._draw_radar_blip(draw, x, y, w, h, ctx, color)

        elif element_type == "aircraft_list":
            self._draw_aircraft_list(draw, x, y, w, h, element, ctx, color)

    def _draw_text(
        self,
        draw: ImageDraw.Draw,
        x: int,
        y: int,
        width: int,
        text: str,
        color: Tuple[int, int, int],
        font_family: Optional[str],
        font_size: Optional[int],
        align: str = "center",
        height: Optional[int] = None,
    ):
        size = font_size or 12
        family = font_family or "default"
        key = (family, size)

        if key not in self._font_cache:
            try:
                # Try system fonts
                self._font_cache[key] = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", size)
            except Exception:
                self._font_cache[key] = ImageFont.load_default()

        font = self._font_cache[key]
        text = str(text)
        bbox = font.getbbox(text)
        text_width = bbox[2] - bbox[0]
        text_height = bbox[3] - bbox[1]

        if align == "center":
            draw_x = x + max(0, (width - text_width) // 2)
        elif align == "right":
            draw_x = x + max(0, width - text_width)
        else:
            draw_x = x

        # Vertically centre the glyph bounding box inside the declared box so
        # cap-height sits near the top and descenders do not spill out.
        draw_y = y + max(0, (size - text_height) // 2)

        # Determine whether the text would spill below the declared element box.
        overflow_bottom = 0
        if height and height > 0:
            overflow_bottom = max(0, (draw_y - y) + bbox[3] - height)

        # Render text into a temporary grayscale buffer so we can threshold the
        # anti-aliased edges.  TrueType fonts can apply subpixel LCD rendering
        # when drawn to an RGB(A) surface, which tints the edges red or blue.
        # Drawing to a grayscale surface forces neutral greyscale anti-aliasing,
        # and thresholding converts edges to fully opaque or fully transparent
        # pixels.  The result is pasted as a solid-colour mask, eliminating
        # colour fringing on low-resolution LED matrices.
        render_w = max(text_width, width)
        render_h = height if height and height > 0 else text_height + 2
        tmp = Image.new("L", (render_w, render_h), 0)
        tmp_draw = ImageDraw.Draw(tmp)
        # Long text is left-aligned so the start of the value remains readable;
        # short text honours the horizontal alignment inside the temp buffer.
        offset_x = 0 if text_width > width else max(0, draw_x - x)
        tmp_draw.text((offset_x, draw_y - y), text, fill=255, font=font)

        # Threshold anti-aliased edges to solid pixels.
        mask = tmp.point(lambda p: 255 if p > 128 else 0)

        # Build a solid-colour image and paste it through the thresholded mask.
        solid = Image.new("RGB", (render_w, render_h), color)
        output = Image.new("RGB", (width, render_h), (0, 0, 0))
        output.paste(solid, (0, 0), mask)
        draw._image.paste(output, (x, y), mask.crop((0, 0, width, render_h)))

    def _draw_weather_icon(
        self,
        img: Image.Image,
        x: int,
        y: int,
        w: int,
        h: int,
        element: Any,
        color: Tuple[int, int, int],
    ) -> None:
        """Draw a condition icon for the current world-weather snapshot."""
        from app.services.weather_icons import cached_weather_icon, weather_icon_key
        from app.services.weather_service import weather_service

        # Prefer live service icon; allow a fixed override via extra.icon for previews.
        extra = getattr(element, "extra", None) or {}
        icon_key = None
        if isinstance(extra, dict):
            icon_key = extra.get("icon") or extra.get("weather_icon")
        if not icon_key:
            try:
                snap = weather_service.get_snapshot()
                icon_key = weather_icon_key(getattr(snap, "weather_code", None))
            except Exception:
                icon_key = "unknown"

        size = max(8, min(int(w or 32), int(h or 32)))
        cache_key = f"weather_icon:{icon_key}:{size}"
        try:
            if cache_key not in self._image_cache:
                self._image_cache[cache_key] = cached_weather_icon(str(icon_key), size)
            icon = self._image_cache[cache_key].copy()
            # Centre inside the element box if non-square.
            px = x + max(0, (int(w) - size) // 2)
            py = y + max(0, (int(h) - size) // 2)
            img.paste(icon, (px, py), icon)
        except Exception:
            # Fallback: simple circle so the slot is never blank on failure.
            try:
                draw = ImageDraw.Draw(img)
                draw.ellipse([x, y, x + w - 1, y + h - 1], outline=color, width=1)
            except Exception:
                pass

    def _draw_image(self, img: Image.Image, x: int, y: int, w: int, h: int, element: Any, ctx: RenderContext):
        path = element.image_path
        # Enrichment is {} when the hex is missing from the aircraft DB. That
        # dict is falsy, but the callsign can still resolve an airline logo
        # (QFA7332 → Qantas). Idle frames have no aircraft and must stay blank.
        if not path and (ctx.aircraft or ctx.enriched):
            enriched = ctx.enriched or {}
            icao = enriched.get("operator_icao")
            callsign = ctx.aircraft.callsign if ctx.aircraft else None
            registration = enriched.get("registration")
            type_code = enriched.get("type_code")
            type_name = enriched.get("type_name")
            logo_path = logo_manager.logo_path_for_aircraft(
                icao,
                callsign,
                registration,
                type_code=type_code,
                type_name=type_name,
                hex_code=ctx.aircraft.hex_code if ctx.aircraft else None,
            )
            if logo_path and logo_path.exists():
                path = str(logo_path)
            else:
                # No brand logo — type-aware silhouette (heli / prop / bizjet / airliner).
                fallback = logo_manager.type_fallback_logo_path(type_code, type_name)
                if fallback.exists():
                    path = str(fallback)

        if not path:
            return

        try:
            if path not in self._image_cache:
                self._image_cache[path] = Image.open(path).convert("RGBA")
            logo = self._image_cache[path].copy()
            logo = logo.resize((w, h), Image.LANCZOS)

            # Threshold the alpha channel to remove anti-aliased colour fringes that
            # become visible red/blue dots on low-resolution LED matrices. Semi-
            # transparent edge pixels are made fully transparent; everything else is
            # kept fully opaque so the logo renders with crisp edges.
            r, g, b, a = logo.split()
            a = a.point(lambda p: 255 if p > 64 else 0)
            logo = Image.merge("RGBA", (r, g, b, a))

            img.paste(logo, (x, y), logo)
        except Exception:
            pass

    def _draw_shape(self, draw: ImageDraw.Draw, x: int, y: int, w: int, h: int, element: Any, color: Tuple[int, int, int]):
        extra = element.extra or {}
        shape = extra.get("shape_type", "rectangle") if isinstance(extra, dict) else "rectangle"
        stroke = 2
        if isinstance(extra, dict):
            try:
                stroke = max(1, int(extra.get("stroke_width") or extra.get("width") or 2))
            except (TypeError, ValueError):
                stroke = 2

        # Clamp box so degenerate sizes still draw something.
        w = max(1, int(w or 1))
        h = max(1, int(h or 1))
        x2, y2 = x + w - 1, y + h - 1
        cx, cy = x + w / 2.0, y + h / 2.0

        if shape in ("rectangle", "rect"):
            draw.rectangle([x, y, x2, y2], outline=color, width=stroke)
        elif shape in ("filled_rectangle", "filled_rect", "box"):
            draw.rectangle([x, y, x2, y2], fill=color)
        elif shape == "circle":
            draw.ellipse([x, y, x2, y2], outline=color, width=stroke)
        elif shape in ("filled_circle", "ellipse"):
            draw.ellipse([x, y, x2, y2], fill=color)
        elif shape == "line":
            draw.line([x, y, x2, y2], fill=color, width=stroke)
        elif shape in ("hline", "horizontal_line"):
            mid = int(round(cy))
            draw.line([x, mid, x2, mid], fill=color, width=stroke)
        elif shape in ("vline", "vertical_line"):
            mid = int(round(cx))
            draw.line([mid, y, mid, y2], fill=color, width=stroke)
        elif shape in (
            "arrow_right",
            "arrow_left",
            "arrow_up",
            "arrow_down",
            "triangle",
            "diamond",
            "chevron_right",
            "chevron_left",
        ):
            points = self._shape_polygon(shape, x, y, w, h)
            if points:
                draw.polygon(points, fill=color)
        else:
            # Unknown shape_type — fall back to outline rectangle so layouts never blank out.
            draw.rectangle([x, y, x2, y2], outline=color, width=stroke)

    @staticmethod
    def _shape_polygon(
        shape: str, x: int, y: int, w: int, h: int
    ) -> List[Tuple[float, float]]:
        """Return polygon points for filled directional shapes, in element box coords."""
        x2, y2 = x + w, y + h
        cx, cy = x + w / 2.0, y + h / 2.0

        if shape == "arrow_right":
            # Shaft on the left, chevron head on the right.
            return [
                (x, y + h * 0.30),
                (x + w * 0.55, y + h * 0.30),
                (x + w * 0.55, y),
                (x2, cy),
                (x + w * 0.55, y2),
                (x + w * 0.55, y + h * 0.70),
                (x, y + h * 0.70),
            ]
        if shape == "arrow_left":
            return [
                (x2, y + h * 0.30),
                (x + w * 0.45, y + h * 0.30),
                (x + w * 0.45, y),
                (x, cy),
                (x + w * 0.45, y2),
                (x + w * 0.45, y + h * 0.70),
                (x2, y + h * 0.70),
            ]
        if shape == "arrow_up":
            return [
                (x + w * 0.30, y2),
                (x + w * 0.30, y + h * 0.45),
                (x, y + h * 0.45),
                (cx, y),
                (x2, y + h * 0.45),
                (x + w * 0.70, y + h * 0.45),
                (x + w * 0.70, y2),
            ]
        if shape == "arrow_down":
            return [
                (x + w * 0.30, y),
                (x + w * 0.30, y + h * 0.55),
                (x, y + h * 0.55),
                (cx, y2),
                (x2, y + h * 0.55),
                (x + w * 0.70, y + h * 0.55),
                (x + w * 0.70, y),
            ]
        if shape == "triangle":
            return [(cx, y), (x2, y2), (x, y2)]
        if shape == "diamond":
            return [(cx, y), (x2, cy), (cx, y2), (x, cy)]
        if shape == "chevron_right":
            # Open chevron / play-style triangle pointing right.
            return [(x, y), (x2, cy), (x, y2), (x + w * 0.35, cy)]
        if shape == "chevron_left":
            return [(x2, y), (x, cy), (x2, y2), (x + w * 0.65, cy)]
        return []

    def _draw_heading_arrow(self, draw: ImageDraw.Draw, x: int, y: int, w: int, h: int, ctx: RenderContext, color: Tuple[int, int, int]):
        heading = ctx.aircraft.heading if ctx.aircraft else None
        if heading is None:
            return

        cx, cy = x + w // 2, y + h // 2
        radius = min(w, h) // 2 - 2
        angle = math.radians(heading - 90)  # 0 is up

        # Arrow head
        tip = (cx + radius * math.cos(angle), cy + radius * math.sin(angle))
        left = (cx + (radius * 0.5) * math.cos(angle + 2.5), cy + (radius * 0.5) * math.sin(angle + 2.5))
        right = (cx + (radius * 0.5) * math.cos(angle - 2.5), cy + (radius * 0.5) * math.sin(angle - 2.5))

        draw.polygon([tip, left, right], fill=color)
        draw.ellipse([cx - 2, cy - 2, cx + 2, cy + 2], fill=color)

    def _draw_vertical_rate(self, draw: ImageDraw.Draw, x: int, y: int, w: int, h: int, element: Any, ctx: RenderContext, color: Tuple[int, int, int]):
        rate = ctx.aircraft.vertical_rate if ctx.aircraft else None
        if rate is None:
            text = "---"
        elif rate > 100:
            text = f"▲ {rate}"
        elif rate < -100:
            text = f"▼ {abs(rate)}"
        else:
            text = "→ level"
        font_size = getattr(element, "font_size", None)
        font_family = getattr(element, "font_family", None)
        self._draw_text(draw, x, y, w, text, color, font_family, font_size or h - 4, height=h)

    def _draw_distance_bar(self, draw: ImageDraw.Draw, x: int, y: int, w: int, h: int, ctx: RenderContext, color: Tuple[int, int, int]):
        dist = ctx.aircraft.distance_km if ctx.aircraft else None
        if dist is None:
            return
        max_dist = 50.0  # km, scale max
        ratio = min(dist / max_dist, 1.0)
        bar_w = int(w * (1.0 - ratio))
        draw.rectangle([x, y, x + w, y + h], outline=(50, 50, 50))
        draw.rectangle([x, y, x + bar_w, y + h], fill=color)
        # The distance value is rendered by a separate data_field element in the
        # redesigned layouts; do not draw a label here to avoid clipping the margin.

    def _draw_radar_blip(self, draw: ImageDraw.Draw, x: int, y: int, w: int, h: int, ctx: RenderContext, color: Tuple[int, int, int]):
        import random
        cx, cy = x + w // 2, y + h // 2
        radius = min(w, h) // 2
        # Draw concentric rings
        for r in range(radius, 0, -10):
            alpha = int(255 * (1 - r / radius))
            c = (color[0] * alpha // 255, color[1] * alpha // 255, color[2] * alpha // 255)
            draw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=c)
        # Sweep line
        sweep_angle = (datetime.utcnow().second % 6) * 60
        angle = math.radians(sweep_angle)
        draw.line([cx, cy, cx + radius * math.cos(angle), cy + radius * math.sin(angle)], fill=color, width=2)

    def _draw_aircraft_list(self, draw: ImageDraw.Draw, x: int, y: int, w: int, h: int, element: Any, ctx: RenderContext, color: Tuple[int, int, int]):
        from app.services.adsb_receiver import receiver

        extra = element.extra or {}
        max_rows = extra.get("max_rows", 5)
        columns = extra.get("columns", ["callsign", "origin", "destination"])
        row_height = extra.get("row_height", 24)
        show_header = extra.get("show_header", True)
        font_size = element.font_size or 12

        closest = receiver.get_closest(n=max_rows)
        if not closest:
            self._draw_text(draw, x, y, w, "No aircraft", color, None, font_size, align="left", height=h)
            return

        # Header
        row_y = y + 4
        if show_header:
            header_text = "  ".join(col.upper()[:8] for col in columns)
            self._draw_text(draw, x + 4, row_y, w - 8, header_text, color, None, font_size, align="left", height=row_height)
            row_y += row_height
            # Separator line
            draw.line([x + 4, row_y - 4, x + w - 4, row_y - 4], fill=(50, 50, 50), width=1)

        # Rows
        for ac in closest[:max_rows]:
            values = {
                "hex_code": ac.hex_code,
                "callsign": ac.callsign or "---",
                "altitude": str(int(ac.altitude)) if ac.altitude is not None else "---",
                "ground_speed": str(int(ac.ground_speed)) if ac.ground_speed is not None else "---",
                "heading": format_heading(ac.heading),
                "distance": f"{ac.distance_km:.1f}" if ac.distance_km is not None else "---",
                "vertical_rate": str(ac.vertical_rate) if ac.vertical_rate is not None else "---",
                "squawk": ac.squawk or "---",
            }

            # Route data from pre-fetched all_routes
            from app.services.airport_service import airport_service

            route = (ctx.all_routes or {}).get(ac.callsign) if ac.callsign else None
            if route:
                values["route"] = f"{route.origin}-{route.destination}"
                values["origin"] = route.origin
                values["destination"] = route.destination
                values.update(
                    airport_service.display_values_for_route(route.origin, route.destination)
                )
            else:
                values["route"] = "---"
                values["origin"] = "---"
                values["destination"] = "---"
                values.update(airport_service.display_values_for_route(None, None))

            # Build row string (city names need a bit more width than ICAO codes)
            row_parts = []
            for col in columns:
                val = values.get(col, "---")
                width = 12 if col.endswith("_city") or col in ("from_city", "to_city") else 10
                row_parts.append(str(val)[:width])
            row_text = "  ".join(row_parts)

            self._draw_text(draw, x + 4, row_y, w - 8, row_text, color, None, font_size, align="left", height=row_height)
            row_y += row_height
            if row_y > y + h:
                break

    def _rotate_point(self, px: float, py: float, cx: float, cy: float, angle_deg: float) -> Tuple[float, float]:
        angle = math.radians(angle_deg)
        cos_a = math.cos(angle)
        sin_a = math.sin(angle)
        rx = cx + (px - cx) * cos_a - (py - cy) * sin_a
        ry = cy + (px - cx) * sin_a + (py - cy) * cos_a
        return rx, ry

    def _draw_radar(self, draw: ImageDraw.Draw, img: Image.Image, element: Any, ctx: RenderContext):
        x, y = element.x, element.y
        w = element.width or 100
        h = element.height or 100
        ring_color = self._parse_color(element.ring_color) or (50, 50, 50)
        dot_color = self._parse_color(element.dot_color) or (255, 0, 0)
        user_color = self._parse_color(element.user_dot_color) or (0, 255, 0)
        bg_color = self._parse_color(element.bg_color)

        if bg_color:
            draw.rectangle([x, y, x + w, y + h], fill=bg_color)

        # Keep the radar circular inside the bounding box
        cx = x + w // 2
        cy = y + h // 2
        radius = min(w, h) // 2 - 2
        range_km = getattr(element, "range_km", 20) or 20

        # Outer circle
        draw.ellipse([cx - radius, cy - radius, cx + radius, cy + radius], outline=ring_color)

        # Range rings
        if getattr(element, 'show_rings', True):
            for step in (0.25, 0.5, 0.75):
                r = int(radius * step)
                if r > 0:
                    draw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=ring_color)

        # N/E/S/W tick marks
        if getattr(element, 'show_ticks', True):
            tick_len = max(3, radius // 10)
            for bearing_deg in (0, 90, 180, 270):
                angle = math.radians(bearing_deg - 90)
                inner_r = radius - tick_len
                outer_r = radius
                x1 = cx + inner_r * math.cos(angle)
                y1 = cy + inner_r * math.sin(angle)
                x2 = cx + outer_r * math.cos(angle)
                y2 = cy + outer_r * math.sin(angle)
                draw.line([(x1, y1), (x2, y2)], fill=ring_color, width=1)

        # Centre user dot
        draw.ellipse([cx - 2, cy - 2, cx + 2, cy + 2], fill=user_color)

        # Aircraft marker
        ac = ctx.aircraft
        if ac and ac.distance_km is not None and ac.bearing is not None:
            ratio = min(ac.distance_km / range_km, 1.0)
            angle = math.radians(ac.bearing - 90)
            dot_x = cx + radius * ratio * math.cos(angle)
            dot_y = cy + radius * ratio * math.sin(angle)

            use_plane = getattr(element, "use_plane_symbol", False)
            heading = getattr(ac, 'heading', None)

            if use_plane and heading is not None:
                # Type-aware silhouette pointing up (0° heading = North), then rotated.
                enriched = ctx.enriched or {}
                plane = aircraft_icon_polygon(
                    type_code=enriched.get("type_code"),
                    type_name=enriched.get("type_name"),
                )
                rotated = [
                    self._rotate_point(dot_x + px, dot_y + py, dot_x, dot_y, heading)
                    for px, py in plane
                ]
                draw.polygon(rotated, fill=dot_color)
            else:
                draw.ellipse([dot_x - 3, dot_y - 3, dot_x + 3, dot_y + 3], fill=dot_color)

    def _resolve_data_field(self, field: Optional[str], fmt: Optional[str], ctx: RenderContext) -> str:
        ac = ctx.aircraft
        enriched = ctx.enriched or {}
        config = ctx.user_config

        if not ac and not ctx.is_idle:
            return "---"

        values = {}
        if ac:
            unit_dist = config.distance_unit if config else "km"
            unit_alt = config.altitude_unit if config else "ft"
            unit_spd = config.speed_unit if config else "kts"

            values.update({
                "hex_code": ac.hex_code,
                "callsign": ac.callsign or "---",
                "altitude": f"{convert_altitude(ac.altitude, unit_alt):.0f}" if ac.altitude is not None else "---",
                "ground_speed": f"{convert_speed(ac.ground_speed, unit_spd):.0f}" if ac.ground_speed is not None else "---",
                "heading": format_heading(ac.heading),
                "distance": f"{convert_distance(ac.distance_km or 0, unit_dist):.1f}" if ac.distance_km is not None else "---",
                "vertical_rate": str(ac.vertical_rate) if ac.vertical_rate is not None else "---",
                "squawk": ac.squawk or "---",
                "messages": str(ac.messages),
                "last_seen": ac.last_seen.strftime("%H:%M:%S"),
            })

        callsign = ac.callsign if ac else None
        registration = enriched.get("registration")
        airline = logo_manager.airline_display_name(
            operator_icao=enriched.get("operator_icao"),
            callsign=callsign,
            registration=registration,
            operator_name=enriched.get("operator"),
            hex_code=ac.hex_code if ac else None,
        )

        values.update({
            "registration": registration or "---",
            "manufacturer": enriched.get("manufacturer") or "---",
            "model": enriched.get("model") or "---",
            "type_code": enriched.get("type_code") or "---",
            "type_name": enriched.get("type_name") or "---",
            "operator": enriched.get("operator") or "---",
            "operator_icao": enriched.get("operator_icao") or "---",
            # Short brand name preferred over legal operator; callsign wins
            # (e.g. QLK on Alliance metal → "QantasLink").
            "airline": airline or "---",
            "cycle_index": str(ctx.cycle_index + 1),
            "total_cycles": str(ctx.total_cycles),
            "current_time": self._local_now(config).strftime("%H:%M:%S"),
            "is_interesting": "1" if ctx.is_interesting else "0",
            "interest_reason": ctx.interest_reason or "---",
        })

        # Live world weather (used by idle World Weather layout)
        try:
            from app.services.weather_service import weather_service

            values.update(weather_service.display_values())
        except Exception:
            values.update({
                "weather_city": "---",
                "weather_country": "---",
                "weather_location": "---",
                "weather_temp": "---",
                "weather_feels_like": "---",
                "weather_condition": "---",
                "weather_humidity": "---",
                "weather_wind": "---",
                "weather_local_time": "---",
                "weather_icon": "unknown",
            })

        # Route data + friendly airport fields (IATA / city)
        from app.services.airport_service import airport_service

        if ctx.route:
            origin = getattr(ctx.route, "origin", None)
            destination = getattr(ctx.route, "destination", None)
            values.update({
                "route": f"{origin}-{destination}",
                "origin": origin or "---",
                "destination": destination or "---",
            })
            values.update(airport_service.display_values_for_route(origin, destination))
        else:
            values.update({
                "route": "---",
                "origin": "---",
                "destination": "---",
                **airport_service.display_values_for_route(None, None),
            })

        if fmt:
            try:
                return fmt.format(**values)
            except (KeyError, ValueError):
                return fmt
        return values.get(field, "---")

    def _evaluate_condition(self, condition: str, ctx: RenderContext) -> bool:
        if condition == "has_logo":
            enriched = ctx.enriched or {}
            icao = enriched.get("operator_icao")
            callsign = ctx.aircraft.callsign if ctx.aircraft else None
            registration = enriched.get("registration")
            type_code = enriched.get("type_code")
            type_name = enriched.get("type_name")
            logo_path = logo_manager.logo_path_for_aircraft(
                icao,
                callsign,
                registration,
                type_code=type_code,
                type_name=type_name,
                hex_code=ctx.aircraft.hex_code if ctx.aircraft else None,
            )
            if logo_path and logo_path.exists():
                return True
            # Type-aware silhouette fallbacks are always available when shipped.
            return logo_manager.type_fallback_logo_path(type_code, type_name).exists()
        if condition == "altitude>0":
            return (ctx.aircraft.altitude or 0) > 0 if ctx.aircraft else False
        if condition == "is_idle":
            return ctx.is_idle
        if condition == "not_idle":
            return not ctx.is_idle
        if condition == "is_interesting":
            return bool(ctx.is_interesting)
        if condition == "not_interesting":
            return not bool(ctx.is_interesting)
        return True

    def _draw_interesting_border(self, img: Image.Image, ctx: RenderContext) -> None:
        """Subtle animated border when an interesting aircraft is shown."""
        draw = ImageDraw.Draw(img)
        # Pulse amber/red for emergency, amber for others.
        reason = (ctx.interest_reason or "").upper()
        phase = int(datetime.utcnow().timestamp() * 4) % 2
        if reason == "EMERGENCY":
            color = (255, 40, 40) if phase == 0 else (180, 20, 20)
        else:
            color = (255, 180, 40) if phase == 0 else (160, 110, 20)
        w, h = img.size
        draw.rectangle([0, 0, w - 1, h - 1], outline=color)
        draw.rectangle([1, 1, w - 2, h - 2], outline=color)

    def _parse_color(self, color_str: Optional[str]) -> Optional[Tuple[int, int, int]]:
        if not color_str:
            return None
        color_str = color_str.lstrip("#")
        if len(color_str) == 6:
            return (
                int(color_str[0:2], 16),
                int(color_str[2:4], 16),
                int(color_str[4:6], 16),
            )
        return None

    def _local_now(self, config: Optional[Any] = None, timezone_name: Optional[str] = None) -> datetime:
        """Current time in the user's configured timezone, falling back to system local time."""
        tz = timezone_name
        if tz is None and config is not None:
            tz = getattr(config, "timezone", None)
        try:
            return datetime.now(ZoneInfo(tz)) if tz else datetime.now()
        except Exception:
            return datetime.now()

    @staticmethod
    def _parse_hhmm(value: Optional[str]) -> Optional[time]:
        """Parse HH:MM or HH:MM:SS into a time, or None if invalid/missing."""
        if not value:
            return None
        text = value.strip()
        for fmt in ("%H:%M", "%H:%M:%S"):
            try:
                return datetime.strptime(text, fmt).time()
            except ValueError:
                continue
        return None

    def _is_in_time_window(
        self, start: Optional[str], end: Optional[str], timezone_name: Optional[str] = None
    ) -> bool:
        """Return True if the current time in the user's timezone falls within the HH:MM window."""
        start_time = self._parse_hhmm(start)
        end_time = self._parse_hhmm(end)
        if start_time is None or end_time is None:
            return False

        now_time = self._local_now(timezone_name=timezone_name).time()
        if start_time < end_time:
            return start_time <= now_time < end_time
        # Interval wraps past midnight (e.g. 22:00 -> 06:00).
        return now_time >= start_time or now_time < end_time

    def _apply_matrix_brightness(self, brightness: int):
        """Apply a brightness value directly to the matrix hardware."""
        if self._matrix and hasattr(self._matrix, "set_brightness"):
            self._matrix.set_brightness(max(0, min(100, brightness)))

    def _handle_night_mode(self, config: Optional[Any]) -> bool:
        """Apply sleep or dim windows. Returns True when rendering should be skipped."""
        timezone_name = config.timezone if config else None
        local_now = self._local_now(config)

        logger.debug(
            "Night-mode check: local_time=%s timezone=%s sleep=%s-%s dim=%s-%s",
            local_now.strftime("%H:%M"),
            timezone_name or "system",
            config.sleep_mode_start if config else None,
            config.sleep_mode_end if config else None,
            config.night_mode_start if config else None,
            config.night_mode_end if config else None,
        )

        in_sleep_window = bool(
            config
            and config.sleep_mode
            and self._is_in_time_window(config.sleep_mode_start, config.sleep_mode_end, timezone_name)
        )
        in_dim_window = bool(
            config
            and config.night_mode
            and self._is_in_time_window(config.night_mode_start, config.night_mode_end, timezone_name)
        )

        if in_sleep_window:
            # Sleep: blank the matrix and skip rendering entirely.
            if not self._sleep_active:
                logger.info("Sleep window active — turning display off")
                self._sleep_active = True
                self._night_mode_active = True
            if self._matrix:
                self._matrix.clear()
            self._framebuffer = None
            return True

        was_sleeping = self._sleep_active
        self._sleep_active = False

        if in_dim_window:
            # Dim: drop to 20% of the configured brightness (min 5%).
            night_brightness = max(5, int(self._brightness * 0.2))
            # Re-apply after leaving sleep (shared flag would otherwise skip dim).
            if not self._night_mode_active or was_sleeping:
                logger.info(f"Night mode dim active — brightness {self._brightness} -> {night_brightness}")
                self._night_mode_active = True
                self._apply_matrix_brightness(night_brightness)
        else:
            if self._night_mode_active:
                logger.info(f"Night mode ended — restoring brightness {self._brightness}")
                self._night_mode_active = False
                self._apply_matrix_brightness(self._brightness)
        return False

    def _output_to_matrix(self, img: Image.Image):
        with self._lock:
            self._framebuffer = img.copy()
            if self._matrix:
                self._matrix.SetImage(img)

    def is_hardware_mode(self) -> bool:
        return getattr(self._matrix, "is_hardware", False)

    def set_brightness(self, brightness: int):
        """Set the user's target brightness.  During night mode the matrix stays
        dimmed until the period ends, but the target is updated so the correct
        level is restored afterwards."""
        brightness = max(0, min(100, brightness))
        self._brightness = brightness
        if not self._night_mode_active:
            self._apply_matrix_brightness(brightness)

    def get_brightness(self) -> int:
        return self._brightness

    def get_framebuffer(self) -> Optional[Image.Image]:
        with self._lock:
            return self._framebuffer.copy() if self._framebuffer else None

    async def run_test_pattern(self):
        """Flash red, green, blue on the LED matrix to verify hardware."""
        if not self.is_hardware_mode():
            logger.warning("Test pattern requested but not in hardware mode")
            return False
        logger.info("Running LED matrix test pattern")
        for color, name in [((255, 0, 0), "red"), ((0, 255, 0), "green"), ((0, 0, 255), "blue")]:
            self._test_color = color
            await asyncio.sleep(1)
        self._test_color = None
        logger.info("LED matrix test pattern complete")
        return True

    def get_diagnostics(self) -> Dict[str, Any]:
        """Return diagnostics about the LED matrix interface."""
        import os
        import getpass
        import grp

        spi_devices = [f for f in os.listdir("/dev") if f.startswith("spi")]
        gpio_access = os.access("/dev/gpiomem", os.R_OK | os.W_OK)
        if not gpio_access and os.path.exists("/dev/gpiochip0"):
            gpio_access = os.access("/dev/gpiochip0", os.R_OK | os.W_OK)

        user = getpass.getuser()
        groups = []
        try:
            for g in grp.getgrall():
                if user in g.gr_mem:
                    groups.append(g.gr_name)
        except Exception:
            pass

        from app.api.config import get_user_config_sync

        config = get_user_config_sync()
        timezone_name = config.timezone if config else None
        local_now = self._local_now(config)

        return {
            "hardware_mode": self.is_hardware_mode(),
            "matrix_type": type(self._matrix).__name__,
            "width": self.width,
            "height": self.height,
            "brightness": self.get_brightness(),
            "hardware_mapping": settings.led_matrix_hardware_mapping,
            "rows": settings.led_matrix_rows,
            "cols": settings.led_matrix_cols,
            "chain": settings.led_matrix_chain,
            "parallel": settings.led_matrix_parallel,
            "pixel_mapper": settings.led_matrix_pixel_mapper,
            "row_address_type": settings.led_matrix_row_address_type,
            "multiplexing": settings.led_matrix_multiplexing,
            "panel_type": settings.led_matrix_panel_type,
            "pwm_bits": settings.led_matrix_pwm_bits,
            "gpio_slowdown": settings.led_matrix_gpio_slowdown,
            "flip_vertical": settings.led_matrix_flip_vertical,
            "rgb_sequence": settings.led_matrix_rgb_sequence,
            "spi_enabled": len(spi_devices) > 0,
            "spi_devices": spi_devices,
            "gpio_access": gpio_access,
            "user": user,
            "groups": groups,
            "timezone": timezone_name or "system",
            "local_time": local_now.strftime("%H:%M:%S"),
        }


# Global singleton
engine = DisplayEngine()
