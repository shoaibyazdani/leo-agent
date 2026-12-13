import React from 'react';
import { Img } from 'remotion';
import { plate } from './Pack';

export const palette = {
  ivory: '#faf8f4',
  mint: '#a8ee81',
  lilac: '#d89bff',
  peach: '#ffb486',
};
const pieces = {
  logo: [688, 20, 296, 86],
  bolt: [152, 47, 252, 242],
  refresh: [219, 261, 239, 216],
  paw: [1264, 146, 266, 258],
} as const;
export type Keycap = Exclude<keyof typeof pieces, 'logo'>;

export const Detail: React.FC<{ name: keyof typeof pieces; width: number }> = ({
  name,
  width,
}) => {
  const [x, y, w, h] = pieces[name];
  const k = width / w;
  return (
    <div
      style={{
        width,
        height: h * k,
        position: 'relative',
        overflow: 'hidden',
        maskImage:
          name === 'logo'
            ? undefined
            : 'radial-gradient(ellipse,black 52%,#000e 58%,transparent 71%)',
        clipPath:
          name === 'logo'
            ? undefined
            : name === 'bolt'
              ? 'polygon(0% 27%,70% 0%,98% 73%,29% 99%)'
              : name === 'paw'
                ? 'polygon(29% 0%,100% 27%,70% 100%,0% 71%)'
                : 'polygon(0% 18%,80% 0%,98% 81%,17% 99%)',
      }}
    >
      <Img
        src={plate}
        style={{
          width: 1672 * k,
          height: 941 * k,
          position: 'absolute',
          left: -x * k,
          top: -y * k,
        }}
      />
    </div>
  );
};

export const Glass: React.FC<{
  name: Keycap;
  size: number;
  t: number;
  phase: number;
}> = ({ name, size, t, phase }) => {
  const angle = (t * 2 * Math.PI) / 7 + phase;
  return (
    <div
      style={{
        position: 'relative',
        width: size,
        mixBlendMode: 'screen',
        transform: `perspective(850px) translateY(${size * 0.052 * Math.sin(angle * 2)}px) rotateX(${12 * Math.sin(angle)}deg) rotateY(${16 * Math.cos(angle)}deg) rotateZ(${6 * Math.sin(angle * 2)}deg)`,
      }}
    >
      <Detail name={name} width={size} />
      <div
        style={{
          position: 'absolute',
          inset: '15%',
          borderRadius: '24%',
          transform: `rotate(${name === 'paw' ? 24 : -18}deg)`,
          background: `linear-gradient(115deg,transparent ${50 + 85 * Math.cos(angle) - 16}%,#ffedff55 ${50 + 85 * Math.cos(angle)}%,transparent ${50 + 85 * Math.cos(angle) + 10}%)`,
        }}
      />
    </div>
  );
};

export const Thread: React.FC<{ d: string; t: number }> = ({ d, t }) => (
  <path
    d={d}
    fill="none"
    stroke="#ffe1c9"
    strokeWidth={3.5}
    strokeLinecap="round"
    strokeDasharray="11 14"
    strokeDashoffset={(-150 * t) / 7}
  />
);

export const Spark: React.FC<{ t: number; at: number; size: number }> = ({
  t,
  at,
  size,
}) => {
  const p = (t - at) / 0.68;
  if (p < 0 || p > 1) return null;
  return (
    <svg
      viewBox="-100 -100 200 200"
      width={size}
      style={{
        position: 'absolute',
        transform: 'translate(-50%,-50%)',
        overflow: 'visible',
      }}
    >
      {Array.from({ length: 7 }, (_, i) => {
        const a = (i * Math.PI * 2) / 7;
        const r = 34 + 55 * (1 - (1 - p) ** 2);
        return (
          <path
            key={i}
            fill={i % 2 ? palette.mint : '#fffac8'}
            d="M0 -14 Q2 -2 10 0 Q2 2 0 14 Q-2 2 -10 0 Q-2 -2 0 -14"
            transform={`translate(${r * Math.cos(a)} ${r * Math.sin(a) + p * p * 21}) rotate(${i * 51 + p * 80}) scale(${Math.sin(p * Math.PI) * (i % 2 ? 0.6 : 1)})`}
          />
        );
      })}
    </svg>
  );
};
