"""
Local, deterministic data exporter & enrichment toolkit for archived Instagram profiles.

100% offline and independent of any external AI API or LLM service.
Generates clean, structured assets ready to feed into any downstream AI agent or web project:
  - creator_brief.md      : Profile summary, top captions, hashtags, cadence, and asset map
  - metadata.csv          : Spreadsheet export (UTF-8 with BOM for Excel emoji compatibility)
  - brand_palette.json/css: Dominant color palette sampled locally via Pillow
  - web_assets/*.webp     : Web-ready WebP images & Reel poster thumbnails (originals preserved)
  - transcripts/          : Local offline speech-to-text via faster-whisper (optional dependency)
"""

from __future__ import annotations

import csv
import json
import re
import shutil
import subprocess
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from typing import Any, Dict, List, Optional, Tuple

from rich.console import Console

from src.config import AppConfig

_HASHTAG_RE = re.compile(r"#([A-Za-z0-9_]{2,60})")
_IMAGE_EXTS = {".jpg", ".jpeg", ".png"}
_VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm"}


def _load_metadata(profile_dir: Path) -> Dict[str, Any]:
    meta_path = profile_dir / "metadata.json"
    if not meta_path.exists():
        return {}
    try:
        return json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _parse_iso_dt(value: str) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# 1. CSV Export (metadata.csv)
# ---------------------------------------------------------------------------
def export_metadata_csv(
    username: str,
    downloads_dir: Path,
    console: Optional[Console] = None,
) -> Optional[Path]:
    """Export downloads/<username>/metadata.json into a clean Excel-friendly CSV."""
    profile_dir = Path(downloads_dir).resolve() / username
    data = _load_metadata(profile_dir)
    items = data.get("items", [])
    if not items:
        return None

    csv_path = profile_dir / "metadata.csv"
    tmp_path = csv_path.with_suffix(".csv.tmp")
    fieldnames = [
        "shortcode",
        "content_type",
        "posted_at",
        "likes",
        "views",
        "comments",
        "url",
        "files",
        "engine",
        "caption",
    ]
    with open(tmp_path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for item in items:
            writer.writerow(
                {
                    "shortcode": item.get("shortcode", ""),
                    "content_type": item.get("content_type", ""),
                    "posted_at": item.get("posted_at", ""),
                    "likes": item.get("likes", 0),
                    "views": item.get("views", 0),
                    "comments": item.get("comments", 0),
                    "url": item.get("url", ""),
                    "files": "; ".join(item.get("files", []) or []),
                    "engine": item.get("engine", ""),
                    "caption": (item.get("caption", "") or "").replace("\r\n", "\n"),
                }
            )
    tmp_path.replace(csv_path)
    if console:
        console.print(f"[green]Exported CSV:[/green] {csv_path.name} ({len(items)} rows)")
    return csv_path


# ---------------------------------------------------------------------------
# 2. Brand Color Palette Extractor (brand_palette.json + brand_palette.css)
# ---------------------------------------------------------------------------
def _rgb_to_hex(rgb: Tuple[int, int, int]) -> str:
    return "#{:02x}{:02x}{:02x}".format(rgb[0], rgb[1], rgb[2])


def _contrast_text_color(rgb: Tuple[int, int, int]) -> str:
    # W3C relative luminance approximation
    lum = (0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]) / 255.0
    return "#111111" if lum > 0.58 else "#ffffff"


def _is_extreme_neutral(rgb: Tuple[int, int, int]) -> bool:
    r, g, b = rgb
    brightness = (r + g + b) / 3.0
    spread = max(rgb) - min(rgb)
    # Filter near-pure white/black washed-out borders while keeping rich dark/light colors
    return (brightness < 14 or brightness > 245) and spread < 12


def extract_brand_palette(
    username: str,
    downloads_dir: Path,
    console: Optional[Console] = None,
    max_images: int = 16,
    palette_size: int = 6,
) -> Optional[Tuple[Path, Path]]:
    """
    Sample dominant colors locally from DP + posts + web thumbnails using Pillow's
    adaptive median-cut quantization. Writes brand_palette.json and brand_palette.css.
    """
    try:
        from PIL import Image  # type: ignore
    except ImportError:
        if console:
            console.print(
                "[yellow]Palette extraction skipped: Pillow is not installed "
                "(pip install Pillow).[/yellow]"
            )
        return None

    profile_dir = Path(downloads_dir).resolve() / username
    candidate_images: List[Path] = []
    for sub in ("dp", "posts", "web_assets"):
        sub_dir = profile_dir / sub
        if sub_dir.exists():
            for p in sorted(sub_dir.rglob("*")):
                if p.is_file() and p.suffix.lower() in (_IMAGE_EXTS | {".webp"}):
                    candidate_images.append(p)
                    if len(candidate_images) >= max_images:
                        break
        if len(candidate_images) >= max_images:
            break

    if not candidate_images:
        if console:
            console.print("[dim]Palette extraction skipped: no image files found to sample.[/dim]")
        return None

    # Build a small composite strip of thumbnails for fast, deterministic quantization
    thumbs: List[Any] = []
    for img_path in candidate_images:
        try:
            with Image.open(img_path) as im:
                rgb_im = im.convert("RGB")
                rgb_im.thumbnail((128, 128))
                thumbs.append(rgb_im)
        except Exception:
            continue

    if not thumbs:
        return None

    total_w = sum(t.width for t in thumbs)
    max_h = max(t.height for t in thumbs)
    composite = Image.new("RGB", (max(1, total_w), max(1, max_h)))
    x_offset = 0
    for t in thumbs:
        composite.paste(t, (x_offset, 0))
        x_offset += t.width

    quantized = composite.quantize(colors=palette_size * 2, method=Image.Quantize.MEDIANCUT)
    raw_palette = quantized.getpalette() or []
    color_counts = quantized.getcolors() or []
    color_counts.sort(reverse=True, key=lambda pair: pair[0])

    selected: List[Dict[str, Any]] = []
    total_pixels = sum(c for c, _ in color_counts) or 1
    for count, idx in color_counts:
        base = idx * 3
        if base + 2 >= len(raw_palette):
            continue
        rgb = (raw_palette[base], raw_palette[base + 1], raw_palette[base + 2])
        if _is_extreme_neutral(rgb) and len(color_counts) > palette_size:
            continue
        hex_code = _rgb_to_hex(rgb)
        if any(entry["hex"] == hex_code for entry in selected):
            continue
        selected.append(
            {
                "hex": hex_code,
                "rgb": list(rgb),
                "weight_pct": round((count / total_pixels) * 100.0, 2),
                "recommended_text": _contrast_text_color(rgb),
            }
        )
        if len(selected) >= palette_size:
            break

    if not selected:
        return None

    role_names = [
        "primary",
        "secondary",
        "accent",
        "surface",
        "muted",
        "highlight",
    ]
    for idx, entry in enumerate(selected):
        entry["role"] = role_names[idx] if idx < len(role_names) else f"color-{idx + 1}"

    json_path = profile_dir / "brand_palette.json"
    css_path = profile_dir / "brand_palette.css"

    payload = {
        "username": username,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "images_sampled": len(thumbs),
        "palette": selected,
    }
    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    css_lines = [
        f"/* Auto-extracted brand palette for @{username} ({len(thumbs)} images sampled) */",
        ":root {",
    ]
    for entry in selected:
        css_lines.append(f"  --brand-{entry['role']}: {entry['hex']};")
        css_lines.append(f"  --brand-{entry['role']}-text: {entry['recommended_text']};")
    css_lines.append("}")
    css_path.write_text("\n".join(css_lines) + "\n", encoding="utf-8")

    if console:
        swatches = " ".join(entry["hex"] for entry in selected)
        console.print(
            f"[green]Extracted brand palette:[/green] {json_path.name}, {css_path.name} "
            f"[dim]({swatches})[/dim]"
        )
    return json_path, css_path


# ---------------------------------------------------------------------------
# 3. Web-Ready Asset Export (WebP Images + Reel Poster Frames)
# ---------------------------------------------------------------------------
def export_web_assets(
    username: str,
    downloads_dir: Path,
    console: Optional[Console] = None,
    max_width: int = 1600,
    webp_quality: int = 82,
) -> Optional[Path]:
    """
    Convert downloaded photos/DP to optimized WebP and extract WebP poster frames
    from Reels/videos (if FFmpeg is on PATH). Originals remain untouched.
    """
    try:
        from PIL import Image  # type: ignore
    except ImportError:
        if console:
            console.print(
                "[yellow]WebP export skipped: Pillow is not installed (pip install Pillow).[/yellow]"
            )
        return None

    profile_dir = Path(downloads_dir).resolve() / username
    web_dir = profile_dir / "web_assets"
    web_dir.mkdir(parents=True, exist_ok=True)

    converted_imgs = 0
    for sub in ("dp", "posts", "highlights", "stories"):
        sub_dir = profile_dir / sub
        if not sub_dir.exists():
            continue
        for src in sub_dir.rglob("*"):
            if not src.is_file() or src.suffix.lower() not in _IMAGE_EXTS:
                continue
            rel = src.relative_to(profile_dir)
            dest = (web_dir / rel).with_suffix(".webp")
            if dest.exists() and dest.stat().st_size > 0:
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                with Image.open(src) as im:
                    rgb_im = im.convert("RGB")
                    if rgb_im.width > max_width:
                        ratio = max_width / float(rgb_im.width)
                        rgb_im = rgb_im.resize(
                            (max_width, max(1, int(rgb_im.height * ratio))),
                            Image.Resampling.LANCZOS,
                        )
                    rgb_im.save(dest, format="WEBP", quality=webp_quality, method=4)
                    converted_imgs += 1
            except Exception:
                continue

    # Extract poster thumbnails from Reels/videos using FFmpeg (if available)
    extracted_posters = 0
    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin:
        for sub in ("reels", "videos"):
            sub_dir = profile_dir / sub
            if not sub_dir.exists():
                continue
            for src in sub_dir.rglob("*"):
                if not src.is_file() or src.suffix.lower() not in _VIDEO_EXTS:
                    continue
                rel = src.relative_to(profile_dir)
                dest = (web_dir / rel).with_name(src.stem + "_poster.webp")
                if dest.exists() and dest.stat().st_size > 0:
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                try:
                    proc = subprocess.run(
                        [
                            ffmpeg_bin,
                            "-y",
                            "-ss",
                            "00:00:01",
                            "-i",
                            str(src),
                            "-vframes",
                            "1",
                            "-vf",
                            f"scale='min({max_width},iw)':-1",
                            str(dest),
                        ],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=30,
                        check=False,
                    )
                    if proc.returncode == 0 and dest.exists() and dest.stat().st_size > 0:
                        extracted_posters += 1
                except Exception:
                    continue

    if console:
        msg = (
            f"[green]Web assets ready:[/green] {web_dir.name}/ "
            f"({converted_imgs} new WebP images, {extracted_posters} video posters)"
        )
        if not ffmpeg_bin:
            msg += " [dim](install FFmpeg to also extract Reel poster frames)[/dim]"
        console.print(msg)
    return web_dir


# ---------------------------------------------------------------------------
# 4. Local Offline Reel Transcription (faster-whisper, optional)
# ---------------------------------------------------------------------------
def transcribe_reels_local(
    username: str,
    downloads_dir: Path,
    *,
    max_videos: int = 10,
    model_size: str = "base",
    console: Optional[Console] = None,
) -> Optional[Path]:
    """
    Transcribe top Reels/videos locally on CPU using faster-whisper (100% offline,
    no cloud AI APIs). Writes individual .txt files + merged all_transcripts.md.
    """
    try:
        from faster_whisper import WhisperModel  # type: ignore
    except ImportError:
        if console:
            console.print(
                "[yellow]Local transcription skipped: 'faster-whisper' is not installed.\n"
                "  Install with: pip install faster-whisper[/yellow]"
            )
        return None

    profile_dir = Path(downloads_dir).resolve() / username
    data = _load_metadata(profile_dir)

    # Prioritize top-performing Reels/videos from metadata.json, fallback to scanning disk
    video_files: List[Tuple[Path, Dict[str, Any]]] = []
    seen_paths: set[Path] = set()
    items = sorted(
        data.get("items", []),
        key=lambda x: (int(x.get("views", 0) or 0), int(x.get("likes", 0) or 0)),
        reverse=True,
    )
    for item in items:
        for rel in item.get("files", []) or []:
            candidate = (Path(downloads_dir).resolve() / rel).resolve()
            if (
                candidate.exists()
                and candidate.suffix.lower() in _VIDEO_EXTS
                and candidate not in seen_paths
            ):
                seen_paths.add(candidate)
                video_files.append((candidate, item))

    for sub in ("reels", "videos"):
        sub_dir = profile_dir / sub
        if sub_dir.exists():
            for p in sorted(sub_dir.rglob("*"), reverse=True):
                rp = p.resolve()
                if rp.is_file() and rp.suffix.lower() in _VIDEO_EXTS and rp not in seen_paths:
                    seen_paths.add(rp)
                    video_files.append((rp, {}))

    targets = video_files[: max(1, max_videos)]
    if not targets:
        if console:
            console.print("[dim]Transcription skipped: no video/reel files found.[/dim]")
        return None

    transcripts_dir = profile_dir / "transcripts"
    transcripts_dir.mkdir(parents=True, exist_ok=True)

    pending = [
        (vp, meta)
        for vp, meta in targets
        if not (transcripts_dir / f"{vp.stem}.txt").exists()
    ]

    if pending:
        if console:
            console.print(
                f"[cyan]Loading local Whisper '{model_size}' model (offline CPU) "
                f"for {len(pending)} video(s)...[/cyan]"
            )
        model = WhisperModel(model_size, device="cpu", compute_type="int8")
        for idx, (video_path, _) in enumerate(pending, start=1):
            if console:
                console.print(
                    f"[dim]  Transcribing [{idx}/{len(pending)}]: {video_path.name}...[/dim]"
                )
            try:
                segments, info = model.transcribe(str(video_path), beam_size=1)
                text = " ".join(seg.text.strip() for seg in segments if seg.text.strip()).strip()
                out_txt = transcripts_dir / f"{video_path.stem}.txt"
                out_txt.write_text(
                    f"# File: {video_path.name}\n"
                    f"# Detected Language: {getattr(info, 'language', 'unknown')}\n\n"
                    f"{text or '(no speech detected)'}\n",
                    encoding="utf-8",
                )
            except Exception as exc:
                if console:
                    console.print(f"[red]  Failed to transcribe {video_path.name}:[/red] {exc}")

    # Compile all transcripts into one clean Markdown file for easy AI ingestion
    merged_md = transcripts_dir / "all_transcripts.md"
    md_lines = [
        f"# Local Reel & Video Transcripts — @{username}",
        "",
        f"Generated locally via `faster-whisper` (`{model_size}`) on "
        f"{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}.",
        "",
    ]
    for txt_file in sorted(transcripts_dir.glob("*.txt")):
        md_lines.append(f"## {txt_file.stem}")
        md_lines.append("")
        md_lines.append(txt_file.read_text(encoding="utf-8").strip())
        md_lines.append("")
        md_lines.append("---")
        md_lines.append("")

    merged_md.write_text("\n".join(md_lines), encoding="utf-8")
    if console:
        console.print(f"[green]Transcripts ready:[/green] {merged_md.relative_to(profile_dir)}")
    return merged_md


# ---------------------------------------------------------------------------
# 5. Deterministic Creator Brief (creator_brief.md)
# ---------------------------------------------------------------------------
def generate_creator_brief(
    username: str,
    downloads_dir: Path,
    console: Optional[Console] = None,
) -> Optional[Path]:
    """
    Compile metadata.json + local artifact paths into a clean Markdown brief
    (downloads/<username>/creator_brief.md) ready to hand off to any AI agent.
    100% deterministic — uses zero external AI APIs.
    """
    profile_dir = Path(downloads_dir).resolve() / username
    data = _load_metadata(profile_dir)
    if not data:
        return None

    profile = data.get("profile", {}) or {}
    items: List[Dict[str, Any]] = data.get("items", []) or []

    # Content counts
    type_counts = Counter(item.get("content_type", "unknown") for item in items)
    likes_list = [int(i.get("likes", 0) or 0) for i in items if i.get("content_type") != "dp"]
    views_list = [int(i.get("views", 0) or 0) for i in items if int(i.get("views", 0) or 0) > 0]

    # Hashtags
    hashtag_counts: Counter[str] = Counter()
    for item in items:
        cap = item.get("caption", "") or ""
        for tag in _HASHTAG_RE.findall(cap):
            hashtag_counts[f"#{tag.lower()}"] += 1

    # Posting dates & cadence
    parsed_dates = [
        dt
        for item in items
        if item.get("content_type") != "dp"
        and (dt := _parse_iso_dt(item.get("posted_at", ""))) is not None
    ]
    parsed_dates.sort()
    date_span_str = "N/A"
    weekday_str = "N/A"
    if parsed_dates:
        oldest = parsed_dates[0].strftime("%Y-%m-%d")
        newest = parsed_dates[-1].strftime("%Y-%m-%d")
        date_span_str = f"{oldest} to {newest} ({len(parsed_dates)} dated posts)"
        day_counts = Counter(dt.strftime("%A") for dt in parsed_dates)
        weekday_str = ", ".join(f"{day} ({cnt})" for day, cnt in day_counts.most_common(3))

    # Top 10 items by engagement
    media_items = [i for i in items if i.get("content_type") != "dp"]
    top_by_engagement = sorted(
        media_items,
        key=lambda x: (int(x.get("views", 0) or 0), int(x.get("likes", 0) or 0)),
        reverse=True,
    )[:10]

    lines: List[str] = [
        f"# Creator Reference Brief: @{profile.get('username') or username}",
        "",
        f"> Generated locally on {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} "
        f"by `instadown` (deterministic offline export — zero external AI calls).",
        "",
        "## 1. Profile Overview",
        "",
        f"- **Handle:** `@{profile.get('username') or username}`",
        f"- **Full Name:** {profile.get('full_name') or 'N/A'}",
        f"- **Profile URL:** https://www.instagram.com/{username}/",
        f"- **Followers:** {profile.get('followers', 'N/A'):,}"
        if isinstance(profile.get("followers"), int)
        else f"- **Followers:** {profile.get('followers', 'N/A')}",
        f"- **Total Profile Posts:** {profile.get('mediacount', 'N/A'):,}"
        if isinstance(profile.get("mediacount"), int)
        else f"- **Total Profile Posts:** {profile.get('mediacount', 'N/A')}",
        f"- **Archived Items:** {len(items)}",
        "",
    ]

    bio = (profile.get("biography") or "").strip()
    if bio:
        lines.extend(["### Biography", "", "```text", bio, "```", ""])

    lines.extend(
        [
            "## 2. Content Mix & Engagement Snapshot",
            "",
            "| Content Type | Archived Count |",
            "| :--- | ---: |",
        ]
    )
    for ctype, cnt in sorted(type_counts.items()):
        lines.append(f"| `{ctype}` | {cnt} |")

    avg_likes = int(sum(likes_list) / len(likes_list)) if likes_list else 0
    med_likes = int(median(likes_list)) if likes_list else 0
    max_likes = max(likes_list) if likes_list else 0
    avg_views = int(sum(views_list) / len(views_list)) if views_list else 0
    max_views = max(views_list) if views_list else 0

    lines.extend(
        [
            "",
            f"- **Likes (avg / median / max):** {avg_likes:,} / {med_likes:,} / {max_likes:,}",
            f"- **Video Views (avg / max):** {avg_views:,} / {max_views:,}",
            f"- **Date Coverage:** {date_span_str}",
            f"- **Most Active Days:** {weekday_str}",
            "",
        ]
    )

    if hashtag_counts:
        top_tags = ", ".join(f"`{tag}` ({cnt})" for tag, cnt in hashtag_counts.most_common(20))
        lines.extend(["## 3. Top Hashtags", "", top_tags, ""])

    if top_by_engagement:
        lines.extend(
            [
                "## 4. Top Performing Content & Captions",
                "",
                "| # | Date | Type | Likes | Views | Shortcode | Local File(s) |",
                "| ---: | :--- | :--- | ---: | ---: | :--- | :--- |",
            ]
        )
        for idx, item in enumerate(top_by_engagement, start=1):
            dt_short = (item.get("posted_at") or "")[:10]
            files_str = ", ".join(f"`{f}`" for f in (item.get("files") or [])[:2])
            lines.append(
                f"| {idx} | {dt_short} | `{item.get('content_type', '')}` | "
                f"{int(item.get('likes', 0) or 0):,} | {int(item.get('views', 0) or 0):,} | "
                f"`{item.get('shortcode', '')}` | {files_str} |"
            )

        lines.extend(["", "### Sample Captions (Top Performing)", ""])
        for idx, item in enumerate(top_by_engagement[:8], start=1):
            cap = (item.get("caption") or "").strip()
            if not cap:
                continue
            snippet = cap if len(cap) <= 450 else cap[:450].rstrip() + "..."
            lines.append(
                f"**{idx}. `{item.get('shortcode', '')}` ({int(item.get('likes', 0) or 0):,} likes)**"
            )
            lines.append(f"> {snippet.replace(chr(10), chr(10) + '> ')}")
            lines.append("")

    # Available Local Companion Artifacts
    companions: List[str] = ["`metadata.json`"]
    for fname in (
        "metadata.csv",
        "brand_palette.json",
        "brand_palette.css",
        "web_assets/",
        "transcripts/all_transcripts.md",
    ):
        if (profile_dir / fname.rstrip("/")).exists():
            companions.append(f"`{fname}`")

    lines.extend(
        [
            "## 5. Local Companion Data Files",
            "",
            "Available in this folder for downstream web design or AI agent ingestion:",
            "",
            "- " + "\n- ".join(companions),
            "",
        ]
    )

    brief_path = profile_dir / "creator_brief.md"
    tmp_path = brief_path.with_suffix(".md.tmp")
    tmp_path.write_text("\n".join(lines), encoding="utf-8")
    tmp_path.replace(brief_path)
    if console:
        console.print(f"[green]Generated Creator Brief:[/green] {brief_path.name}")
    return brief_path


# ---------------------------------------------------------------------------
# Master Post-Processing Orchestrator
# ---------------------------------------------------------------------------
def run_post_processing(
    username: str,
    config: AppConfig,
    console: Optional[Console] = None,
) -> Dict[str, Optional[Path]]:
    """Run all enabled local deterministic exports for `username`."""
    outputs: Dict[str, Optional[Path]] = {}
    downloads_dir = config.downloads_dir

    if config.optimize_web:
        outputs["web_assets"] = export_web_assets(username, downloads_dir, console=console)

    if config.extract_palette:
        pal = extract_brand_palette(username, downloads_dir, console=console)
        if pal:
            outputs["brand_palette_json"], outputs["brand_palette_css"] = pal

    if config.transcribe_reels:
        outputs["transcripts"] = transcribe_reels_local(
            username,
            downloads_dir,
            max_videos=config.transcribe_limit,
            model_size=config.whisper_model,
            console=console,
        )

    if config.export_csv:
        outputs["csv"] = export_metadata_csv(username, downloads_dir, console=console)

    if config.generate_brief:
        outputs["creator_brief"] = generate_creator_brief(username, downloads_dir, console=console)

    return outputs
