import { animate } from 'framer-motion';
import { useEffect, useRef } from 'react';
import { usePrefersReducedMotion } from '../motion';

/** Counts smoothly to a new value by writing the text directly, without re-rendering React. */
export default function AnimatedNumber({ value, format, className }) {
  const ref = useRef(null);
  const from = useRef(value);
  const reduced = usePrefersReducedMotion();

  useEffect(() => {
    const node = ref.current;
    if (!node || value == null) return undefined;
    if (reduced) {
      node.textContent = format(value);
      from.current = value;
      return undefined;
    }
    const controls = animate(from.current ?? value, value, {
      duration: 0.7,
      ease: [0.2, 0.8, 0.2, 1],
      onUpdate: (v) => {
        node.textContent = format(v);
      },
    });
    from.current = value;
    return () => controls.stop();
  }, [value, format, reduced]);

  return (
    <span ref={ref} className={className}>
      {value == null ? '—' : format(value)}
    </span>
  );
}
