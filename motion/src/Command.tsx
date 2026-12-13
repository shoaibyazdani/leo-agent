import React from 'react';
import {
  AbsoluteFill,
  Img,
  staticFile,
  useCurrentFrame,
  useVideoConfig,
} from 'remotion';
import { z } from 'zod';
import { Detail, palette } from './Brand';

export const demoSchema = z.object({
  headline: z.string().trim().min(1).max(17),
  command: z.string().trim().min(1).max(22),
  result: z.string().trim().min(1).max(30),
});
export const demo = {
  headline: 'Check for updates',
  command: '/update check',
  result: 'Already up to date',
};

// The terminal shows example copy. Never connect a promo composition to a live shell.
export const Command: React.FC<z.infer<typeof demoSchema>> = ({
  headline,
  command,
  result,
}) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const t = frame / fps;
  const progress = Math.min(1, Math.max(0, (t - 0.46) / 1.6), (7 - t) / 0.6);
  const reveal = Math.max(0, Math.min(1, (t - 3.2) / 0.28, (6.32 - t) / 0.25));
  const blink = 0.56 + 0.44 * Math.cos(t * 4 * Math.PI);
  return (
    <AbsoluteFill
      style={{
        background: 'black',
        color: palette.ivory,
        fontFamily: 'Inter,sans-serif',
      }}
    >
      <div
        style={{
          position: 'absolute',
          top: 262,
          left: 0,
          width: 1920,
          height: 900,
          overflow: 'hidden',
        }}
      >
        <Img
          src={staticFile('homepage.png')}
          style={{
            width: '100%',
            position: 'absolute',
            top: -96,
            clipPath:
              'polygon(47% 8%,100% 8%,100% 76%,0 76%,0 59%,37% 59%,37% 51%,41.5% 49%,41.5% 39%,44% 37%,47% 31%)',
          }}
        />
        <div
          style={{
            position: 'absolute',
            left: 930,
            top: 0,
            width: 840,
            height: 320,
            mixBlendMode: 'screen',
            background: `radial-gradient(ellipse at ${50 - 35 * Math.cos((t * 2 * Math.PI) / 7)}% 48%,#d471ff33,transparent 43%)`,
          }}
        />
      </div>
      <div style={{ position: 'absolute', left: 83, top: 180 }}>
        <Detail name="logo" width={222} />
      </div>
      <div
        style={{
          position: 'absolute',
          left: 84,
          top: 364,
          width: 725,
          fontSize: headline.length > 13 ? 93 : 105,
          lineHeight: 0.98,
          fontWeight: 900,
          letterSpacing: '-.065em',
          overflowWrap: 'anywhere',
        }}
      >
        {headline}
      </div>
      <div
        style={{
          position: 'absolute',
          left: 85,
          top: 665,
          width: 632,
          padding: '30px 28px',
          borderRadius: 32,
          background: 'linear-gradient(120deg,#211b25,#101013)',
          border: '2px solid #45374b',
          font: 'bold 39px monospace',
          boxShadow: '0 20px 54px #0008',
        }}
      >
        <span style={{ color: palette.lilac }}>› </span>
        {command.slice(0, Math.floor(progress * command.length))}
        <span style={{ opacity: blink }}>▌</span>
        <div
          style={{
            fontSize: 31,
            marginTop: 18,
            height: 37,
            color: palette.mint,
          }}
        >
          {t >= 2.06 && t < 3.2 ? (
            'Running' + '.'.repeat(1 + (Math.floor(t * 4) % 3))
          ) : (
            <span style={{ opacity: reveal }}>✓ {result}</span>
          )}
        </div>
      </div>
    </AbsoluteFill>
  );
};
