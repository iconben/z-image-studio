/** Brush canvas for selecting image regions to regenerate. */
export class MaskEditor {
    /** @param {HTMLCanvasElement} canvas Overlay canvas matching the source image. */
    constructor(canvas) {
        this.canvas = canvas;
        this.context = canvas.getContext('2d');
        this.brushSize = 40;
        this.strokes = [];
        this.currentStroke = null;
        this.painting = false;
        this.hasPaint = false;
        canvas.addEventListener('pointerdown', event => this.start(event));
        canvas.addEventListener('pointermove', event => this.move(event));
        canvas.addEventListener('pointerup', event => this.stop(event));
        canvas.addEventListener('pointercancel', event => this.stop(event));
    }

    /** Resize the mask to source pixels and discard strokes from a previous image. */
    reset(width, height) {
        this.canvas.width = width;
        this.canvas.height = height;
        this.strokes = [];
        this.currentStroke = null;
        this.hasPaint = false;
    }

    /** Clear all painted regions. */
    clear() {
        this.context.clearRect(0, 0, this.canvas.width, this.canvas.height);
        this.strokes = [];
        this.currentStroke = null;
        this.hasPaint = false;
    }

    /** Restore the canvas before the latest brush stroke. */
    undo() {
        if (!this.strokes.length) return;
        this.strokes.pop();
        this.context.clearRect(0, 0, this.canvas.width, this.canvas.height);
        this.renderStrokes(this.context, 0.65);
        this.hasPaint = this.strokes.length > 0;
    }

    /** Map a pointer location from displayed size to source pixels. */
    point(event) {
        const rect = this.canvas.getBoundingClientRect();
        return {
            x: (event.clientX - rect.left) * this.canvas.width / rect.width,
            y: (event.clientY - rect.top) * this.canvas.height / rect.height,
        };
    }

    /** Begin a new paint stroke. */
    start(event) {
        event.preventDefault();
        this.painting = true;
        this.canvas.setPointerCapture(event.pointerId);
        const point = this.point(event);
        this.currentStroke = { size: this.brushSize, points: [point] };
        this.strokes.push(this.currentStroke);
        this.drawPoint(this.context, point, this.brushSize, 0.65);
        this.hasPaint = true;
    }

    /** Continue a brush stroke. */
    move(event) {
        if (!this.painting) return;
        event.preventDefault();
        const point = this.point(event);
        const points = this.currentStroke.points;
        this.drawLine(this.context, points[points.length - 1], point, this.currentStroke.size, 0.65);
        points.push(point);
    }

    /** Paint a single click as a circular brush mark. */
    drawPoint(context, point, size, opacity) {
        context.fillStyle = `rgba(255,255,255,${opacity})`;
        context.beginPath();
        context.arc(point.x, point.y, size / 2, 0, Math.PI * 2);
        context.fill();
    }

    /** Draw one brush segment between two source pixel coordinates. */
    drawLine(context, from, to, size, opacity) {
        context.strokeStyle = `rgba(255,255,255,${opacity})`;
        context.lineWidth = size;
        context.lineCap = 'round';
        context.lineJoin = 'round';
        context.beginPath();
        context.moveTo(from.x, from.y);
        context.lineTo(to.x, to.y);
        context.stroke();
    }

    /** Replay strokes for display or for an opaque output mask. */
    renderStrokes(context, opacity) {
        for (const stroke of this.strokes) {
            this.drawPoint(context, stroke.points[0], stroke.size, opacity);
            for (let index = 1; index < stroke.points.length; index++) {
                this.drawLine(context, stroke.points[index - 1], stroke.points[index], stroke.size, opacity);
            }
        }
    }

    /** End the current brush stroke. */
    stop(event) {
        if (!this.painting) return;
        this.painting = false;
        this.currentStroke = null;
        if (this.canvas.hasPointerCapture(event.pointerId)) this.canvas.releasePointerCapture(event.pointerId);
    }

    /** Export an opaque grayscale mask with white painted regions. */
    async toBlob() {
        const mask = document.createElement('canvas');
        mask.width = this.canvas.width;
        mask.height = this.canvas.height;
        const context = mask.getContext('2d');
        context.fillStyle = 'black';
        context.fillRect(0, 0, mask.width, mask.height);
        this.renderStrokes(context, 1);
        return new Promise(resolve => mask.toBlob(resolve, 'image/png'));
    }
}
