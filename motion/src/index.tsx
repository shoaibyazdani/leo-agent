import { Cinema, cinemaSchema } from './Cinema';
import cinema from '../presets/cinema.json';
import { demo, demoSchema, Command } from './Command';
import { z } from 'zod';
import React from 'react';
import {
  OffthreadVideo,
  staticFile,
  cancelRender,
  continueRender,
  delayRender,
  AbsoluteFill,
  Composition,
  registerRoot,
  useCurrentFrame,
  useVideoConfig,
} from 'remotion';
import '@fontsource/inter/latin-900.css';
import '@fontsource/inter/latin-800.css';
import { Detail, Glass, Thread, Spark, palette } from './Brand';
import { Pack } from './Pack';

export const schema = z.object({
  clip: z.string().regex(/^(?:[a-zA-Z0-9_-]+[.](?:mp4|webm))?$/),
  line1: z.string().trim().min(1).max(16),
  line2: z.string().trim().min(1).max(16),
  feature: z.string().trim().min(1).max(24),
  accent: z.enum(['mint', 'peach', 'lilac']),
  command: z.string().trim().min(1).max(22),
});
export const approval: z.infer<typeof schema> = {
  clip: '',
  line1: 'What’s new',
  line2: 'in LEO?',
  feature: 'Update approvals',
  accent: 'mint',
  command: '/update apply',
};
type Props = typeof approval;
export const Campaign: React.FC<Props> = ({
  line1,
  line2,
  feature,
  accent,
  command,
  clip,
}) => {
  const frame = useCurrentFrame();
  const [fontReady, setFontReady] = React.useState(false);
  React.useLayoutEffect(() => {
    const handle = delayRender('Brand fonts');
    Promise.all([
      document.fonts.load('900 100px Inter'),
      document.fonts.load('800 100px Inter'),
    ])
      .then(() => {
        setFontReady(true);
        continueRender(handle);
      })
      .catch(cancelRender);
  }, []);
  const { fps, width, height } = useVideoConfig();
  const t = frame / fps;
  if (!fontReady) return null;
  const wide = width > height;
  const portrait = width < height;
  const k = width / 1672;
  const h = height / k;
  const scale = wide ? 1 : portrait ? 1.24 : 1.2;
  const y = h - 541 * scale;
  const titleY = wide ? 109 : portrait ? 528 : 256;
  const heading = wide ? 119 : portrait ? 197 : 164;
  const context = document.createElement('canvas').getContext('2d')!;
  context.font = '900 100px Inter, sans-serif';
  const font = Math.min(
    heading,
    ((wide ? 755 : 1490) * 100) /
      Math.max(
        context.measureText(line1).width,
        context.measureText(line2).width,
      ),
  );
  const ribbonSize = Math.min(
    wide ? 43 : 69,
    ((wide ? 730 : 1340) * 100) / context.measureText(feature).width,
  );
  const keyY = portrait ? 1620 : y - 364;
  const tint =
    accent === 'mint'
      ? palette.mint
      : accent === 'peach'
        ? palette.peach
        : palette.lilac;
  return (
    <AbsoluteFill style={{ background: 'black', overflow: 'hidden' }}>
      <div
        style={{
          width: 1672,
          height: h,
          position: 'absolute',
          transformOrigin: 'top left',
          transform: `scale(${k})`,
          fontFamily: 'Inter,sans-serif',
          color: palette.ivory,
        }}
      >
        <div
          style={{
            position: 'absolute',
            left: 836,
            top: wide ? 24 : portrait ? 272 : 93,
            transform: 'translateX(-50%)',
          }}
        >
          <Detail name="logo" width={wide ? 264 : 364} />
        </div>
        <div
          style={{
            position: 'absolute',
            top: titleY + (heading - font) * 0.91,
            width: '100%',
            textAlign: 'center',
            fontSize: font,
            fontWeight: 900,
            lineHeight: 0.91,
            letterSpacing: '-.065em',
          }}
        >
          {line1}
          <br />
          {line2}
        </div>
        <div
          style={{
            position: 'absolute',
            left: 836,
            top: wide ? 334 : titleY + heading * 2.13,
            whiteSpace: 'nowrap',
            transform: 'translateX(-50%)',
            background: tint + '31',
            color: tint,
            borderRadius: 100,
            padding: wide ? '9px 38px' : '17px 50px',
            fontSize: ribbonSize,
            fontWeight: 800,
            letterSpacing: '-.04em',
          }}
        >
          {feature}
        </div>
        {portrait && (
          <div
            style={{
              position: 'absolute',
              top: 1245,
              width: '100%',
              textAlign: 'center',
              font: 'bold 78px monospace',
              color: palette.lilac,
            }}
          >
            <span style={{ color: tint }}>› </span>
            {command.slice(
              0,
              Math.floor(
                Math.min(1, t / 0.96, (7 - t) / 0.53) * command.length,
              ),
            )}
            <span style={{ opacity: 0.55 + 0.45 * Math.cos(t * Math.PI * 4) }}>
              ▌
            </span>
          </div>
        )}
        <div
          style={{
            position: 'absolute',
            left: 836 * (1 - scale),
            top: y,
            width: 1672 * scale,
            height: 541 * scale,
          }}
        >
          {clip ? (
            <OffthreadVideo
              muted
              src={staticFile(clip)}
              style={{ width: '100%', height: '100%', objectFit: 'cover' }}
            />
          ) : (
            <Pack seconds={t} width={Math.round(width * scale)} />
          )}
          {!clip &&
            [0, 1, 2].map((i) => (
              <div
                key={i}
                style={{
                  position: 'absolute',
                  left: (1070 - i * 25) * scale,
                  top: (260 + i * 72) * scale,
                }}
              >
                <Spark t={t} at={1.13 + i} size={207 * scale} />
              </div>
            ))}
        </div>
        <svg
          width={1672}
          height={h}
          style={{ position: 'absolute', top: 0, mixBlendMode: 'screen' }}
        >
          <Thread
            d={
              wide
                ? 'M211 197 C84 241 97 342 242 349 M416 388 Q515 398 522 495'
                : `M184 ${keyY + 202} Q-12 ${y + 6} 310 ${y + 89}`
            }
            t={t}
          />
          <Thread
            d={
              wide
                ? 'M1466 325 C1650 478 1326 346 1201 451'
                : `M1410 ${keyY + 238} Q1635 ${y + 18} 1255 ${y + 68}`
            }
            t={t}
          />
        </svg>
        {(
          [
            [
              'bolt',
              wide ? 159 : 94,
              wide ? 45 : keyY,
              wide ? 232 : portrait ? 357 : 290,
            ],
            [
              'refresh',
              wide ? 223 : 663,
              wide ? 264 : keyY + 87,
              wide ? 216 : portrait ? 340 : 268,
            ],
            [
              'paw',
              wide ? 1267 : 1200,
              wide ? 139 : keyY - 1,
              wide ? 260 : 333,
            ],
          ] as const
        ).map(([name, x, top, size], i) => (
          <div
            key={name}
            style={{
              position: 'absolute',
              left: x,
              top,
              mixBlendMode: 'screen',
            }}
          >
            <Glass name={name} size={size} t={t} phase={i * 2.1} />
          </div>
        ))}
      </div>
    </AbsoluteFill>
  );
};
const Root = () => (
  <>
    <Composition
      id="LeoCinema"
      width={1200}
      height={1200}
      fps={30}
      durationInFrames={300}
      component={Cinema}
      schema={cinemaSchema}
      defaultProps={cinema}
    />{' '}
    <Composition
      id="LeoCommand"
      width={1920}
      height={1080}
      fps={30}
      durationInFrames={210}
      schema={demoSchema}
      component={Command}
      defaultProps={demo}
    />{' '}
    {(
      [
        ['Wide', 1920, 1080],
        ['Square', 1080, 1080],
        ['Story', 1080, 1920],
      ] as const
    ).map(([name, w, h]) => (
      <Composition
        key={name}
        id={'Leo' + name}
        width={w}
        height={h}
        fps={30}
        durationInFrames={210}
        schema={schema}
        component={Campaign}
        defaultProps={approval}
      />
    ))}
  </>
);
registerRoot(Root);
