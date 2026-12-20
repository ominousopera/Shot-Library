// Render an icon SVG to a square PNG with a soft drop shadow under the tile.
// Usage: osascript -l JavaScript render.js <in.svg> <out.png> <size>
// Uses macOS's own SVG renderer (CoreSVG via NSImage), so no extra packages are needed.
// CoreSVG ignores SVG filters, so the shadow is drawn here, once, around the whole picture.
ObjC.import('AppKit');

function bitmap(n) {
  return $.NSBitmapImageRep.alloc.initWithBitmapDataPlanesPixelsWidePixelsHighBitsPerSampleSamplesPerPixelHasAlphaIsPlanarColorSpaceNameBytesPerRowBitsPerPixel(
    null, n, n, 8, 4, true, false, $.NSDeviceRGBColorSpace, 0, 0);
}

function drawInto(rep, draw) {
  $.NSGraphicsContext.saveGraphicsState;
  var ctx = $.NSGraphicsContext.graphicsContextWithBitmapImageRep(rep);
  ctx.imageInterpolation = $.NSImageInterpolationHigh;
  $.NSGraphicsContext.setCurrentContext(ctx);
  draw();
  $.NSGraphicsContext.restoreGraphicsState;
}

function run(argv) {
  var svg = $.NSImage.alloc.initWithContentsOfFile(argv[0]);
  if (!svg || svg.isNil()) throw new Error('Could not read ' + argv[0]);
  var n = parseInt(argv[2], 10);
  var k = n / 1024;
  var rect = $.NSMakeRect(0, 0, n, n);

  // 1. The picture itself, without effects.
  var flat = bitmap(n);
  drawInto(flat, function () {
    svg.drawInRectFromRectOperationFraction(rect, $.NSZeroRect, $.NSCompositingOperationSourceOver, 1.0);
  });
  var flatImage = $.NSImage.alloc.initWithSize($.NSMakeSize(n, n));
  flatImage.addRepresentation(flat);

  // 2. The same picture drawn once with a shadow, so only the tile's outline casts it.
  var out = bitmap(n);
  drawInto(out, function () {
    var shadow = $.NSShadow.alloc.init;
    shadow.shadowOffset = $.NSMakeSize(0, -10 * k);
    shadow.shadowBlurRadius = 24 * k;
    shadow.shadowColor = $.NSColor.colorWithSRGBRedGreenBlueAlpha(0, 0, 0, 0.35);
    shadow.set;
    flatImage.drawInRectFromRectOperationFraction(rect, $.NSZeroRect, $.NSCompositingOperationSourceOver, 1.0);
  });

  var png = out.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $());
  if (!png.writeToFileAtomically(argv[1], true)) throw new Error('Could not write ' + argv[1]);
}
