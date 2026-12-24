# Draw panel

Read this before changing drawing tools, canvas gestures, inpaint scheduling,
or drawing save/export behavior. Drawing shares the scene, cursors, and history
routing with the [text engine](text_engine.md); changes must preserve both modes.

## Ownership

| Concern | Owner |
| --- | --- |
| Tool selection, settings, accumulated masks, completion handling | [`DrawingPanel`](../../ballontranslator/ui/drawingpanel.py) |
| Input, gesture state, cancellation, previews, history routing | [`CustomGV` and `Canvas`](../../ballontranslator/ui/canvas.py) |
| Brush/shape rasterization and drawing composition | [`image_edit.py`](../../ballontranslator/ui/image_edit.py) |
| Reversible drawing and image/mask edits | [`drawing_commands.py`](../../ballontranslator/ui/drawing_commands.py) |
| Inpainter preparation, scheduling, request validity | [`ModuleManager`](../../ballontranslator/ui/module_manager.py) |
| Saved tool preferences | [`DrawPanelConfig`](../../ballontranslator/utils/config.py) |
| Page changes and saving | [`MainWindow`](../../ballontranslator/ui/mainwindow.py), [`ProjImgTrans`](../../ballontranslator/utils/proj_imgtrans.py) |

Extend these owners rather than adding parallel gesture, composition, or
scheduling paths.

## State transitions

The selected tool, active gesture, retained mask, and outstanding inpaint request
have different lifetimes. A completed Ctrl-held mask survives mouse release;
an inpaint request can finish after the user changes tools or pages. A selected
tool can also be temporarily disabled while work is pending. Do not infer one
state from another.

Review press, move, release, cancellation, and asynchronous completion together.
Small changes to one handler can otherwise affect a later, unrelated action.

| Boundary | Contract to preserve |
| --- | --- |
| Mouse release | Only the initiating button can finish a gesture. A late release must not reuse a retained mask or turn it into an erase operation. |
| Tool or brush-mode change | Clear the old gesture and incompatible pending state without forgetting physically held modifiers. Broad canvas cleanup is not interchangeable with tool cleanup. |
| Modifier release | Ctrl accumulates inpaint masks as well as constraining Shift segments. Releasing it during an active stroke must wait for mouse release before submission. |
| Escape, history changes, mode exit, hide/deactivation, page replacement | Cancel applicable gestures and invalidate their anchors so later input cannot commit stale work. Application shortcuts and scene handlers must agree on cancellation. |
| Inpaint completion or failure | Restore input only for the tool that is still selected and visible. A temporary busy state must not discard a valid line anchor; completion must not reactivate a tool the user left. |
| Leaving the view | Hide guides, and keep modifier-key events from recreating them outside the canvas. |

Polygon inpainting owns a list of page-space vertices in `Canvas`, separate
from brush masks and text rectangles. Enter or clicking within four viewport
pixels of the first vertex closes a polygon with at least three vertices. Ctrl
bypasses start-point snapping in both preview and input. Left-click vertices select inpainting; right-click vertices select restoration
of the original image inside the polygon. Escape or the opposite mouse button
cancels the draft; completion hands its clipped interior mask to the same selection
submission path as the wand. The draft is a control overlay, excluded from
export and history; tool/page/history/deactivation boundaries discard it.

Keep brush, shape-fill, and text-creation gestures independent. Paint and eraser
anchors must not connect to each other, and magic wand must remain outside the
brush-segment path. Coordinate conversion must agree between mouse events,
keyboard-driven previews, and committed pixels at every zoom level.

## Asynchronous work

Drawing requests use their own inpainter/profile selection while sharing module
resources with the full-page pipeline. Keep requests on the existing scheduler:
freeze settings and input when submitted, then validate the source before both
starting and applying work. Page identity alone is insufficient because undo
can change pixels in the same image object.

Submitting a rectangle consumes the selection once, even while its preview
remains visible. With **Use mask** enabled, the rectangle bounds both RGB
context and alpha sampling. With it disabled, LLM providers receive only the
selection without a mask. Local inpainters mask the entire selection and can
read surrounding RGB pixels even at page corners. Keep extra context outside
the edit mask and undo region.

Qwen uses the same area ratio and per-side padding limits for drawing, selected
blocks and full pages. Its local edits sample transparency within the tool's
original 2.5× window independently of RGB padding. Other local inpainters
keep rectangle alpha sampling inside the selection.

Rectangle **Fill with Background Color** estimates the actual background color
from the dominant color group on the selection boundary. Nearby colors share
one group to tolerate compression. It traces external contours of differing
pixels (ignoring channel differences up to eight levels), fills enclosed regions,
and applies the ordinary dilation before committing the mask and flat color
together to image history. This mode requires Use mask and bypasses model inference. **Color Component Mask** fills external
contours around pixels whose RGB channel range exceeds four levels, applies dilation,
and submits the resulting mask to the selected inpainter. Rectangle crops use
exclusive right/bottom bounds so edge pixels are included.

The rectangle method **Watermark** contains automatic removal, template restoration
and sample collection. Its action selector retains the saved method IDs 7, 5 and 6.
Ordinary background filling and color-component masking remain independent.
**Collect Template Sample** saves an immutable sample under the project's
`assets/watermark_templates` directory from the original or edited page
on mouse release, with optional flat-background filling, including previously
collected samples. Escape cancels an unfinished drag; subsequent drags collect
more samples without locking the rectangle tool. Right-button dragging restores
the original image and clears the selected mask through page drawing history. Sample-only commands use project-scoped
history that survives page changes; collection with filling shares one page drawing
undo command. Collection mode routes Undo and Redo to the latest applicable
collection command without editing a different page. Samples retain
whether their background is known. Automatic detection records a known background
only when the rectangle border off the mark is that color and the mark absorbed no
adjoining artwork; a sample fitted as if artwork were the flat color stains every
restoration. **Restore from Template** estimates per-pixel
transmission and the composited overlay from contrasting known backgrounds, or
from a white reference and repeated dark observations across unknown grayscale
backgrounds. If the fully covered pixels agree on one opacity, it applies to the
whole mark; otherwise only sufficiently confident estimated pixels can be
restored. An area that looks like the flat background is transparent, such as the
inside of an outlined letter, unless it stays bright on other backgrounds.
Select a rectangle around the complete mark at the same scale. Automatic
selection compares chroma and fits the local background chroma for colored pages;
the template selector can restrict the candidates.
Only pixels with a recoverable transmission are inverted. An unmatched
selection has an empty mask and does not alter the page. The restoration mask
is not dilated and commits image/mask changes together through drawing history.
The restored color mode affects only pixels in the restoration mask; automatic
judges the untouched source page, not the rectangle. Export
and import exchange project samples in a ZIP archive and retain existing samples. The manager stages named groups, sample exclusions, and explicit sample deletions.
Deletion commits only on confirmed Save and removes the selected sample files.
`analyze_watermark_samples()` owns grouping: a named group, or for ungrouped
samples a detected mark, splits into variants of exactly aligned samples, since
JPEG chroma blocks render one mark differently by its position on the page. Each variant fits its
own template and records the samples it used; in a named group a variant lacking
contrast may borrow its siblings' samples. A named group can instead merge all its
variants into one template, or fix the mark's opacity so that one flat-background
sample suffices. These settings live under the reserved `__groups__` key of
`management.json` and are carried by the ZIP; enabling one on an automatic group
names it.

**Collect from all pages at this position** measures a colored mark that repeats at
one place. `scan_fixed_watermark()` reads the original pages on a worker and skips
those without the mark. One pure white and one pure black page end the scan early;
otherwise the bright and dark extremes of all pages are combined. The result is
stored as an ordinary white and black sample pair. Earlier samples of the mark are
excluded and the group's manual opacity is cleared; one undo command reverts both.

**Automatic removal** chooses between filling and restoring per rectangle. A matched
template locates the mark; `_fill_around_mark()` then fills it if one color
surrounds the mark and the restored pixels show that color below it, and otherwise
the restoration is kept, with `_clean_restored_background()` painting only its
noise where one color dominates. Without a match only a colored mark on a flat neutral
background is filled, and only if it lies whole inside the rectangle. The request keeps both results so that retrying can swap
them; the retry replaces the last drawing command only while it is still the
newest one.

**Erase on All Pages** (`ui/watermark_batch.py`) applies the same choice to every
page without a rectangle. `WatermarkLocator` searches whole pages for all colored
templates and tries places that matched before first; templates without a match
change nothing. The main window saves the current page and drains the image writer
before a batch, and a modal progress window keeps the project unchanged while
workers read and write the other pages. The current page is only computed there and
changed through ordinary undo commands. Erasing again from the original replaces
only the mark and earlier masks that end near it, so erased text survives. The last
batch can be taken back until the project changes; pages edited since are kept.

The group removal policy is automatic, inverse restoration, or fill and inpaint.
Automatic treats a contiguous near-opaque stroke as sufficient, even when it is
only part of the mark. Fixed-position scans also record repeated bright neutral
strokes over darker surroundings as outline evidence on the measured sample.
Rectangle automatic removal and batch removal use the same policy. A forced
inverse uses the fitted model directly. Fill and inpaint fills locally flat areas and applies the rectangle dilation setting
only to the mask sent to the drawing inpainter. Contrasting flat samples can also
identify small omitted strokes near the template. Each gains a one-pixel rim
independent of the main mask dilation. Rectangle processing uses the existing worker and commits the filled
and inpainted pixels as one edit after source validation. For batch processing,
the prepared non-prompt model is shared behind a lock and inpainted pages are
listed for review.

Restoration first compares chroma as collected, on the GUI thread. If no template
matches, it rescores the best places on colored backgrounds with the median
surrounding color, which thin lines cannot shift, and then compares only fine color
detail, which soft colored artwork lacks. Only when that also fails does `match_watermark_contours()` search by the edges a template predicts,
on a worker: grayscale templates always, colored ones when the rotation and size
option is on. The staged rectangle owns the search; replacing or clearing it
cancels the search, and a late result for another rectangle is ignored. Grayscale
samples need a flat background. The automatic watermark color judges the mark's own
pixels and refuses nearly opaque ones, which are usually text. The manager lists marks and variants
and shows each variant's fitted appearance, opacity, confidence, used samples,
and what to collect next. It flags as Mismatch a flat-background sample that the
mark's other samples contradict, checked across all variants of the mark; flagged
samples are still fitted until unchecked. The ZIP carries group names and exclusions with the samples.

Tool/page changes and late worker results must be safe in either order. Discard
obsolete results without terminating native inference. Preparation completion
is not necessarily thread completion; preserve the continuation path that waits
for the worker to become available.

Preview work has a separate lifetime from inference. Invalidate obsolete previews
when their inputs change, avoid copying entire pages on every pointer movement,
and keep workers independent of widget lifetime.

## History and persistence

Pen and shape edits belong to the drawing layer; inpaint and restoration belong
to the page image and mask. Keep those targets separate and route commands through
the canvas so undo and dirty-state accounting stay consistent. Shape fill must
not acquire an inpainting dependency.

Display and saving consume the same drawing composite. Changes must invalidate
it even when an existing image is edited in place. Guides must be excluded from
export, but hiding a guide does not cancel a gesture or remove its live pixels.

Review opacity must not alter saved pixels; intrinsic stroke/fill alpha must
survive saving. Bordered shape previews use the same page-clipped rasterizer as
committed shapes, composing fill and border before review opacity is applied.
Preview and drawing-layer display use smooth raster sampling at canvas zoom;
preview crops include a transparent sampling margin within the page. Saved
pixels remain at page resolution.
Check both the saved inpainted image and final result, and restore
temporary render state even when export fails. Persist tool preferences, not
anchors, pressed buttons, or previews.

## Verification

Follow [repository verification](../../AGENTS.md#verification). Exercise real
input sequences, including both release orders for overlapping mouse buttons,
held modifiers across tool changes, cancellation during a stroke, and late
inpaint completion after page/history changes. Include save/reload and export
failure paths when changing drawing pixels or render state.

| Area | Tests |
| --- | --- |
| Brush and shape gestures | `tests/test_brush_lines.py`, `tests/test_shape_fill.py` |
| Stroke cleanup and cursor handoff | `tests/test_canvas_stroke_lifecycle.py`, `tests/test_canvas_cursor_lifecycle.py` |
| Inpaint scheduling and drawing profiles | `tests/test_canvas_inpaint_lifecycle.py`, `tests/test_drawing_inpainter.py` |
| Wand selection and preview lifetime | `tests/test_inpaint_magic_wand.py`, `tests/test_magic_wand_canvas.py`, `tests/test_inpaint_polygon.py` |
| Configuration and save/export | `tests/test_drawpanel_config.py`, `tests/test_editing_layer_opacity.py` |

Shared scene-event changes also need coverage for path ordering, text alpha-mask
editing, and text-transform undo. Verify binding-sensitive behavior under both
PyQt5 and PyQt6; report any native behavior that offscreen tests cannot establish.
