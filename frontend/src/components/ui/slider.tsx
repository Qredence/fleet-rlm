"use client";

import {
  forwardRef,
  useRef,
  useState,
  useEffect,
  useCallback,
  useMemo,
  type HTMLAttributes,
} from "react";
import {
  motion,
  useMotionValue,
  useTransform,
  animate,
  AnimatePresence,
  type MotionValue,
} from "motion/react";
import { Slider as SliderPrimitive } from "@base-ui/react/slider";
import { cn } from "@/lib/utils";
import { spring } from "@/lib/springs";
import { fontWeights } from "@/lib/font-weight";
import { useShape } from "@/lib/shape-context";

const PIP_SIZE = 5;

// Strict `<`: a value exactly halfway between two entries snaps to the lower.
function nearestStepIndex(v: number, steps: number[]): number {
  let idx = 0;
  for (let i = 1; i < steps.length; i++) {
    if (Math.abs(steps[i] - v) < Math.abs(steps[idx] - v)) idx = i;
  }
  return idx;
}

// A partial final step still has a selectable maximum.
function uniformStepValues(min: number, max: number, step: number): number[] {
  const values = Array.from({ length: Math.ceil((max - min) / step) }, (_, i) => min + i * step);
  return [...values.filter((value) => value < max), max];
}

function maxValueChars(
  min: number,
  max: number,
  variant: "pips" | "scrubber",
  pipSteps: number[],
  formatValue: (v: number) => string
): number {
  const candidates = variant === "pips" && pipSteps.length > 0 ? pipSteps : [min, max];
  return Math.max(...candidates.map((v) => String(formatValue(v)).length));
}

// The drag and animation handlers are omitted because rest props spread onto
// a motion.div, whose own types for those names clash with the DOM ones.
interface SliderProps
  extends Omit<HTMLAttributes<HTMLDivElement>, "onChange" | "defaultValue" | "onDrag" | "onDragStart" | "onDragEnd" | "onDragOver" | "onAnimationStart"> {
  value: number;
  onChange: (value: number) => void;
  onValueCommit?: (value: number) => void;
  onValueCancel?: () => void;
  min?: number;
  max?: number;
  step?: number;
  variant?: "pips" | "scrubber";
  label?: string;
  formatValue?: (v: number) => string;
  disabled?: boolean;
  /** Blocks edits visually and functionally while keeping keyboard focus intact (e.g. mid-save). */
  busy?: boolean;
}

// A 32px bordered row with the label at the start and the value at the end.
// "pips" draws a dot per step and springs the fill on every snap; "scrubber"
// fills continuously, glued to the cursor. Both mark the value with a 2px
// handle line, and label and value go muted → foreground on spring.fast while
// hovered or focused.
export const Slider = forwardRef<HTMLDivElement, SliderProps>(
  (
    {
      value,
      onChange,
      onValueCommit,
      onValueCancel,
      min = 0,
      max = 100,
      step = 1,
      variant = "pips",
      label,
      "aria-label": accessibleLabel = label,
      formatValue = String,
      disabled = false,
      busy = false,
      className,
      ...props
    },
    ref
  ) => {
    const blocked = disabled || busy;
    const containerRef = useRef<HTMLDivElement>(null);
    // Row presses and the scrubber's handle strip track their drags apart.
    const dragging = useRef(false);
    const dragValueRef = useRef<number | null>(null);
    const handleGrabOffset = useRef<number | null>(null);
    const handleMoved = useRef(false);
    const [isHovered, setIsHovered] = useState(false);
    const [isPressed, setIsPressed] = useState(false);
    const [isFocused, setIsFocused] = useState(false);
    const [hoverPreview, setHoverPreview] = useState<{
      left: number;
      width: number;
      snappedValue: number;
      cursorX: number;
    } | null>(null);
    // Set 100ms into a hover; reset as soon as the hover ends.
    const [hoverDelayDone, setHoverDelayDone] = useState(false);
    const shape = useShape();

    // Show hover tooltip after 100ms delay
    // The preview bar appears on the first move; only the tooltip waits, so
    // sweeping the cursor across the slider doesn't flash it.
    if (!isHovered && hoverDelayDone) setHoverDelayDone(false);
    useEffect(() => {
      if (!isHovered) return;
      const id = setTimeout(() => setHoverDelayDone(true), 100);
      return () => clearTimeout(id);
    }, [isHovered]);
    const showHoverTooltip = isHovered && hoverDelayDone;

    // The forwarded ref and rest props land on the bordered row, not the outer
    // wrapper; containerRef keeps a local handle for measuring.
    const mergedRef = useCallback(
      (el: HTMLDivElement | null) => {
        containerRef.current = el;
        if (typeof ref === "function") (ref as React.RefCallback<HTMLDivElement>)(el);
        else if (ref) (ref as React.RefObject<HTMLDivElement | null>).current = el;
      },
      [ref]
    );

    const pipSteps = useMemo(
      () => variant === "pips" ? uniformStepValues(min, max, step) : [],
      [min, max, step, variant]
    );
    const valueCh = maxValueChars(min, max, variant, pipSteps, formatValue);
    const getValueAtFraction = useCallback(
      (fraction: number) => {
        const raw = min + Math.max(0, Math.min(1, fraction)) * (max - min);
        if (variant === "pips") return pipSteps[nearestStepIndex(raw, pipSteps)];
        return Math.max(min, Math.min(max, Math.round((raw - min) / step) * step + min));
      },
      [min, max, step, variant, pipSteps]
    );

    // Fill motion value
    const fillPercent = useMotionValue(
      max === min ? 0 : Math.max(0, Math.min(1, (value - min) / (max - min)))
    );
    // Small offset when value is at min so the handle line stays visible
    // 8px for pips, 17px for scrubber, eased in and out on spring.fast as the
    // value lands on or leaves min.
    const zeroTarget = variant === "pips" ? 8 : 17;
    const zeroOffset = useMotionValue(value === min ? zeroTarget : 0);

    const fillWidthStyle = useTransform(fillPercent, (p) => `${p * 100}%`);
    // Scrubber handle strip: 8px wide, ending at the fill edge (plus
    // zeroOffset at min).
    const handleLeftStyle = useTransform(
      [fillPercent, zeroOffset] as MotionValue<number>[],
      ([p, zo]) => `calc(${(p as number) * 100}% - 8px + ${zo as number}px)`
    );
    // Scrubber line: 9px behind the fill edge, which at min would put it past
    // the row's left edge; zeroOffset (17px) brings it back to 8px.
    const handleLineLeftStyle = useTransform(
      [fillPercent, zeroOffset] as MotionValue<number>[],
      ([p, zo]) => `calc(${(p as number) * 100}% - 9px + ${zo as number}px)`
    );
    // Pips fill: its edge runs from 20px at p = 0 to the full width at p = 1,
    // a few px past the active pip, so the mask hides that pip and the handle
    // line stands in for it. At min, zeroOffset × 2.5 (20px) cancels the 20px
    // base and the fill empties.
    const pipsFillWidthStyle = useTransform(
      [fillPercent, zeroOffset] as MotionValue<number>[],
      ([p, zo]) => `calc(${(p as number) * 100}% + ${20 - 20 * (p as number) - (zo as number) * 2.5}px)`
    );
    // Pips line: centered 12px in from each edge at the extremes (the pips
    // row's px-3 inset), so it stays visible at min without zeroOffset.
    const pipsHandleLineLeftStyle = useTransform(
      fillPercent,
      (p) => `calc(${p * 100}% + ${11 - 24 * p}px)`
    );
    // Hides pips under the fill with a 2px feather, tracking the fill edge.
    const pipsMaskStyle = useTransform(
      [fillPercent, zeroOffset] as MotionValue<number>[],
      ([p, zo]) => {
        const offset = 20 - 20 * (p as number) - (zo as number) * 2.5;
        return `linear-gradient(to right, transparent calc(${(p as number) * 100}% + ${offset}px), black calc(${(p as number) * 100}% + ${offset + 2}px))`;
      }
    );

    // --- Hover preview computation ---
    const computeHoverPreview = useCallback(
      (clientX: number) => {
        const el = containerRef.current;
        if (!el) return;
        const rect = el.getBoundingClientRect();
        // Use clientWidth (padding box) — CSS % and absolute left/width are relative to it
        const w = el.clientWidth;
        if (w <= 0 || rect.width <= 0) return;
        const snappedVal = getValueAtFraction((clientX - rect.left) / rect.width);
        const snappedPercent = max === min ? 0 : (snappedVal - min) / (max - min);
        const snappedX = snappedPercent * w;

        // Current handle position — for pips, match the visual fill edge offset
        const currentPercent = fillPercent.get();
        let handleX: number;
        if (variant === "pips") {
          const zo = zeroOffset.get();
          handleX = currentPercent * w + (20 - 20 * currentPercent - zo * 2.5);
        } else {
          handleX = currentPercent * w;
        }

        // Extend hover bar to container edges at extremes so there's no gap.
        // Clamp tooltip center inside the track so compact popups don't clip its ends.
        const edgeX = snappedVal === min ? 0 : snappedVal === max ? w : snappedX;
        const left = Math.min(handleX, edgeX);
        const width = Math.abs(edgeX - handleX);
        const tooltipX = w > 56 ? Math.max(28, Math.min(w - 28, snappedX)) : snappedX;
        setHoverPreview({ left, width, snappedValue: snappedVal, cursorX: tooltipX });
      },
      [variant, getValueAtFraction, min, max, fillPercent, zeroOffset]
    );

    // Sync fill on programmatic value change
    // Arrow keys land here too, springing on spring.fast; skipped during
    // either drag.
    useEffect(() => {
      if (dragging.current || handleGrabOffset.current !== null) return;
      const percent = max === min ? 0 : Math.max(0, Math.min(1, (value - min) / (max - min)));
      animate(fillPercent, percent, spring.fast);
      animate(zeroOffset, value === min ? zeroTarget : 0, spring.fast);
    }, [value, min, max, variant, fillPercent, zeroOffset, zeroTarget]);

    // Visual x over visual width: the ratio holds at any ancestor scale, so
    // no layout normalization is needed. Clamping maps presses in the 8px
    // gutters to min or max.
    const getValueFromX = useCallback(
      (clientX: number) => {
        const rect = containerRef.current?.getBoundingClientRect();
        if (!rect || rect.width <= 0) return min;
        return getValueAtFraction((clientX - rect.left) / rect.width);
      },
      [getValueAtFraction, min]
    );

    const handlePointerDown = useCallback(
      (e: React.PointerEvent<HTMLDivElement>) => {
        if (blocked) return;
        if (e.pointerType === "mouse" && e.button !== 0) return;
        e.preventDefault();
        dragging.current = true;
        setIsPressed(true);
        // A press anywhere jumps to the snapped value; the fill springs there
        // on spring.fast.
        const newVal = getValueFromX(e.clientX);
        dragValueRef.current = newVal;
        onChange(newVal);
        const newPercent = max === min ? 0 : Math.max(0, Math.min(1, (newVal - min) / (max - min)));
        animate(fillPercent, newPercent, spring.fast);
        animate(zeroOffset, newVal === min ? zeroTarget : 0, spring.fast);
        (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
      },
      [blocked, getValueFromX, onChange, fillPercent, zeroOffset, zeroTarget, min, max]
    );

    const handlePointerMove = useCallback(
      (e: React.PointerEvent<HTMLDivElement>) => {
        if (!dragging.current) return;
        const newVal = getValueFromX(e.clientX);
        dragValueRef.current = newVal;
        onChange(newVal);
        const newPercent = max === min ? 0 : Math.max(0, Math.min(1, (newVal - min) / (max - min)));
        // Scrubber: set directly, so the fill stays glued to the cursor.
        // Pips: spring per snap, so each jump between pips eases.
        if (variant === "scrubber") {
          fillPercent.set(newPercent);
        } else {
          animate(fillPercent, newPercent, spring.fast);
        }
        animate(zeroOffset, newVal === min ? zeroTarget : 0, spring.fast);
      },
      [getValueFromX, onChange, variant, fillPercent, zeroOffset, zeroTarget, min, max]
    );

    // No settle step on release: every move already landed on a snapped value.
    const handlePointerUp = useCallback(() => {
      const committed = dragging.current ? dragValueRef.current : null;
      dragging.current = false;
      dragValueRef.current = null;
      setIsPressed(false);
      setHoverPreview(null);
      if (committed !== null) onValueCommit?.(committed);
    }, [onValueCommit]);

    const handlePointerCancel = useCallback(() => {
      const wasDragging = dragging.current;
      dragging.current = false;
      dragValueRef.current = null;
      setIsPressed(false);
      setHoverPreview(null);
      if (wasDragging) onValueCancel?.();
    }, [onValueCancel]);

    // A grab starts at the current value. Keep the offset for the drag so
    // the handle's wider hit area does not move the value on press.
    const handleResizePointerDown = useCallback(
      (e: React.PointerEvent<HTMLDivElement>) => {
        if (blocked) return;
        if (e.pointerType === "mouse" && e.button !== 0) return;
        const rect = containerRef.current?.getBoundingClientRect();
        if (!rect || rect.width <= 0) return;
        e.preventDefault();
        e.stopPropagation();
        const percent = max === min ? 0 : (value - min) / (max - min);
        handleGrabOffset.current = e.clientX - rect.left - percent * rect.width;
        handleMoved.current = false;
        dragValueRef.current = value;
        setIsPressed(true);
        (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
      },
      [blocked, value, min, max]
    );

    const handleResizePointerMove = useCallback(
      (e: React.PointerEvent<HTMLDivElement>) => {
        const offset = handleGrabOffset.current;
        if (offset === null) return;
        const newVal = getValueFromX(e.clientX - offset);
        handleMoved.current = true;
        dragValueRef.current = newVal;
        onChange(newVal);
        fillPercent.set(max === min ? 0 : Math.max(0, Math.min(1, (newVal - min) / (max - min))));
        animate(zeroOffset, newVal === min ? zeroTarget : 0, spring.fast);
      },
      [getValueFromX, onChange, fillPercent, zeroOffset, zeroTarget, min, max]
    );

    const handleResizePointerUp = useCallback(() => {
      const committed = handleGrabOffset.current !== null && handleMoved.current ? dragValueRef.current : null;
      handleGrabOffset.current = null;
      handleMoved.current = false;
      dragValueRef.current = null;
      setIsPressed(false);
      setHoverPreview(null);
      if (committed !== null) onValueCommit?.(committed);
    }, [onValueCommit]);

    const handleResizePointerCancel = useCallback(() => {
      const wasDragging = handleGrabOffset.current !== null;
      handleGrabOffset.current = null;
      handleMoved.current = false;
      dragValueRef.current = null;
      setIsPressed(false);
      setHoverPreview(null);
      if (wasDragging) onValueCancel?.();
    }, [onValueCancel]);

    const handleRadixChange = useCallback(
      (newValues: number[]) => {
        if (blocked) return;
        const next = variant === "pips" ? pipSteps[newValues[0]] : newValues[0];
        onChange(next);
        onValueCommit?.(next);
      },
      [blocked, onChange, onValueCommit, variant, pipSteps]
    );

    // Hover or keyboard focus brightens the label and value and grows the
    // handle line.
    const isActive = isHovered || isFocused;

    // Hover state and the preview live on this wrapper, so the 8px gutters
    // count as hovering too.
    return (
      <div
        className="relative w-full touch-none"
        onPointerEnter={() => { if (!blocked) setIsHovered(true); }}
        onPointerLeave={() => {
          if (!blocked) {
            setIsHovered(false);
            setHoverPreview(null);
          }
        }}
        onMouseMove={(e) => {
          if (blocked || dragging.current || handleGrabOffset.current !== null) return;
          computeHoverPreview(e.clientX);
        }}
      >
        {/* Extended hit area — 8px beyond each edge */}
        {/* The row paints over its middle, so this only catches the 8px
            gutters, which getValueFromX clamps to min or max. */}
        <div
          className="absolute cursor-ew-resize"
          style={{ left: -8, right: -8, top: 0, bottom: 0 }}
          onPointerDown={handlePointerDown}
          onPointerMove={handlePointerMove}
          onPointerUp={handlePointerUp}
          onPointerCancel={handlePointerCancel}
          onLostPointerCapture={handlePointerCancel}
        />
        {/* Hover value tooltip — outside overflow-hidden container */}
        <AnimatePresence>
          {hoverPreview && showHoverTooltip && !isPressed && (
            <motion.div
              key="hover-tooltip"
              className="absolute -translate-x-1/2 pointer-events-none z-20"
              initial={{ opacity: 0, y: 4 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: 4, transition: spring.fast.exit }}
              transition={spring.fast}
              style={{
                left: hoverPreview.cursorX,
                top: -30,
              }}
            >
              <span
                className={cn("text-[length:var(--fs-caption,12px)] leading-[var(--lh-caption,16px)] text-background tabular-nums whitespace-nowrap bg-foreground px-2 py-1", shape.bg)}
                style={{ fontVariationSettings: fontWeights.normal }}
              >
                {formatValue(hoverPreview.snappedValue)}
              </span>
            </motion.div>
          )}
        </AnimatePresence>

      {/* The focus ring is a box shadow, which the row's own overflow-hidden
          can't clip. */}
      <motion.div
        ref={mergedRef}
        className={cn(
          "relative w-full h-8 select-none touch-none border overflow-hidden",
          // The transparent outline only shows in forced colors, which drop the
          // box shadow.
          isFocused ? "border-ring ring-3 ring-ring/50 outline-hidden" : "border-border",
          variant === "scrubber"
            ? "flex items-center gap-3 px-4 cursor-ew-resize"
            : "cursor-ew-resize",
          shape.bg,
          blocked && "opacity-50 pointer-events-none",
          className
        )}
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={handlePointerUp}
        onPointerCancel={handlePointerCancel}
        onLostPointerCapture={handlePointerCancel}
        {...props}
      >
        {/* Invisible Base UI Slider for keyboard nav + a11y */}
        {/* [&_*]:pointer-events-none keeps its thumb off the hit path too, so
            presses always reach the row. */}
        <SliderPrimitive.Root
          value={[variant === "pips" ? nearestStepIndex(value, pipSteps) : value]}
          onValueChange={(v) => handleRadixChange(v as number[])}
          min={variant === "pips" ? 0 : min}
          max={variant === "pips" ? pipSteps.length - 1 : max}
          step={variant === "pips" ? 1 : step}
          disabled={disabled}
          className="absolute inset-0 opacity-0 pointer-events-none [&_*]:pointer-events-none"
        >
          <SliderPrimitive.Control className="w-full h-full">
            <SliderPrimitive.Track className="w-full h-full">
              <SliderPrimitive.Indicator />
            </SliderPrimitive.Track>
            <SliderPrimitive.Thumb
              index={0}
              aria-label={accessibleLabel}
              aria-busy={busy || undefined}
              aria-disabled={busy || undefined}
              getAriaValueText={variant === "pips" ? () => formatValue(value) : undefined}
              className="block outline-none"
              onFocus={(e) => {
                if ((e.currentTarget as HTMLElement).matches(":focus-visible")) setIsFocused(true);
              }}
              onBlur={() => setIsFocused(false)}
            />
          </SliderPrimitive.Control>
        </SliderPrimitive.Root>

        {/* Hover preview */}
        {/* Same 40% accent bar as the compact design, from the fill edge to
            the snapped hover value. Unrounded; at min or max the row's clip
            rounds its outer end. */}
        <motion.div
          className="absolute inset-y-0 pointer-events-none z-[3]"
          initial={false}
          animate={{
            opacity: hoverPreview && !isPressed ? 1 : 0,
          }}
          transition={{ opacity: { duration: 0.15 } }}
          style={{
            left: hoverPreview ? hoverPreview.left : 0,
            width: hoverPreview ? hoverPreview.width : 0,
            backgroundColor: "color-mix(in srgb, var(--color-accent) 40%, transparent)",
          }}
        />

        {/* Pips: dots layer — z-[1] */}
        {variant === "pips" && (
          <motion.div
            className="absolute inset-0 pointer-events-none z-[1]"
            style={{ WebkitMaskImage: pipsMaskStyle, maskImage: pipsMaskStyle }}
          >
            {pipSteps.map((pipValue) => {
              // The active pip goes full foreground. At rest it only shows at
              // min; elsewhere the mask hides it behind the handle line.
              const isActivePip = pipValue === value;
              const percent = max === min ? 0 : (pipValue - min) / (max - min);
              return (
                <div
                  key={pipValue}
                  className="absolute top-1/2 -translate-1/2 flex items-center justify-center"
                  style={{ left: `calc(${percent * 100}% + ${12 - 24 * percent}px)`, width: PIP_SIZE, height: PIP_SIZE }}
                >
                  <motion.div
                    className="rounded-full"
                    initial={false}
                    animate={{
                      backgroundColor: isActivePip ? "var(--foreground)" : "var(--muted-foreground)",
                      opacity: isActivePip ? 1 : 0.3,
                    }}
                    transition={spring.fast}
                    style={{ width: PIP_SIZE, height: PIP_SIZE }}
                  />
                </div>
              );
            })}
          </motion.div>
        )}

        {/* Pips: label + value BG layer — z-[2] (occludes dots behind text) */}
        {/* Transparent-text copies of the label and value on bg-background,
            sized like the visible text so pips never cross the words. */}
        {variant === "pips" && (
          <div className="absolute inset-0 flex items-center px-2 z-[2] pointer-events-none" aria-hidden>
            {label && (
              <span className="text-[length:var(--fs-body,13px)] leading-[var(--lh-body,20px)] px-2 bg-background text-transparent select-none">
                {label}
              </span>
            )}
            <span
              className="text-[length:var(--fs-body,13px)] leading-[var(--lh-body,20px)] tabular-nums ml-auto px-2 bg-background text-transparent select-none"
              style={{ minWidth: `${valueCh}ch` }}
            >
              {formatValue(value)}
            </span>
          </div>
        )}

        {/* Pips: fill — z-[3] */}
        {variant === "pips" && (
          <motion.div
            className="absolute left-0 top-0 bottom-0 pointer-events-none z-[3]"
            style={{
              width: pipsFillWidthStyle,
              backgroundColor: "var(--active)",
            }}
          />
        )}

        {/* Pips: handle line — z-[3] */}
        {/* 2px wide. Active (hover or focus) shrinks the inset 8 → 7, 2px
            taller in all; color steps 25% → 50% → 100% foreground for rest,
            hover, focus. */}
        {variant === "pips" && (
          <motion.div
            className="absolute rounded-full pointer-events-none z-[3]"
            initial={false}
            animate={{
              top: isActive ? 7 : 8,
              bottom: isActive ? 7 : 8,
              backgroundColor: isFocused
                ? "var(--foreground)"
                : isHovered
                ? "color-mix(in srgb, var(--foreground) 50%, transparent)"
                : "color-mix(in srgb, var(--foreground) 25%, transparent)",
            }}
            transition={spring.fast}
            style={{
              left: pipsHandleLineLeftStyle,
              width: 2,
            }}
          />
        )}

        {/* Pips: label + value text layer — z-[4] */}
        {variant === "pips" && (
          <div className="absolute inset-0 flex items-center px-2 z-[4] pointer-events-none">
            {label && (
              <motion.span
                className="text-[length:var(--fs-body,13px)] leading-[var(--lh-body,20px)] px-2"
                initial={false}
                animate={{ color: isActive ? "var(--foreground)" : "var(--muted-foreground)" }}
                transition={spring.fast}
              >
                {label}
              </motion.span>
            )}
            {/* minWidth reserves the widest end's length in ch, so the value
                slot keeps its width as the number changes. */}
            <motion.span
              className="text-[length:var(--fs-body,13px)] leading-[var(--lh-body,20px)] tabular-nums ml-auto px-2"
              initial={false}
              animate={{ color: isActive ? "var(--foreground)" : "var(--muted-foreground)" }}
              transition={spring.fast}
              style={{ minWidth: `${valueCh}ch`, textAlign: "right" }}
            >
              {formatValue(value)}
            </motion.span>
          </div>
        )}

        {/* Scrubber: fill */}
        {/* Width maps straight from fillPercent, with no offsets. */}
        {variant === "scrubber" && (
          <motion.div
            className="absolute left-0 top-0 bottom-0 pointer-events-none"
            style={{
              width: fillWidthStyle,
              backgroundColor: "var(--active)",
            }}
          />
        )}

        {/* Scrubber: handle line */}
        {/* Same sizes and color steps as the pips line. */}
        {variant === "scrubber" && (
          <motion.div
            className="absolute rounded-full pointer-events-none z-10"
            initial={false}
            animate={{
              top: isActive ? 7 : 8,
              bottom: isActive ? 7 : 8,
              backgroundColor: isFocused
                ? "var(--foreground)"
                : isHovered
                ? "color-mix(in srgb, var(--foreground) 50%, transparent)"
                : "color-mix(in srgb, var(--foreground) 25%, transparent)",
            }}
            transition={spring.fast}
            style={{
              left: handleLineLeftStyle,
              width: 2,
            }}
          />
        )}

        {/* Scrubber: label */}
        {variant === "scrubber" && label && (
          <motion.span
            className="text-[length:var(--fs-body,13px)] leading-[var(--lh-body,20px)] shrink-0 z-10"
            initial={false}
            animate={{ color: isActive ? "var(--foreground)" : "var(--muted-foreground)" }}
            transition={spring.fast}
          >
            {label}
          </motion.span>
        )}

        {/* Scrubber: flex-1 spacer + value */}
        {variant === "scrubber" && (
          <>
            <div className="flex-1" />
            <motion.span
              className="text-[length:var(--fs-body,13px)] leading-[var(--lh-body,20px)] shrink-0 tabular-nums text-right z-10"
              initial={false}
              animate={{ color: isActive ? "var(--foreground)" : "var(--muted-foreground)" }}
              transition={spring.fast}
              style={{ minWidth: `${valueCh}ch` }}
            >
              {formatValue(value)}
            </motion.span>
          </>
        )}

        {/* Resize handle (scrubber only) */}
        {/* An 8px grab strip at the handle line, above the text (z-20). */}
        {variant === "scrubber" && (
          <motion.div
            className="absolute top-0 bottom-0 w-2 cursor-ew-resize z-20"
            style={{ left: handleLeftStyle }}
            onPointerDown={handleResizePointerDown}
            onPointerMove={handleResizePointerMove}
            onPointerUp={handleResizePointerUp}
            onPointerCancel={handleResizePointerCancel}
            onLostPointerCapture={handleResizePointerCancel}
          />
        )}
      </motion.div>
      </div>
    );
  }
);

Slider.displayName = "Slider";
