import React from 'react';
import {
  AbsoluteFill,
  Audio,
  Img,
  staticFile,
  useCurrentFrame,
} from 'remotion';
import { z } from 'zod';
import '@fontsource/inter/latin-600.css';
import { Detail, Spark, palette } from './Brand';

export const cinemaSchema = z.object({
  request: z.string().trim().min(1).max(17),
  action: z.string().trim().min(1).max(21),
  command: z.string().trim().min(1).max(24),
  sound: z.boolean(),
});
type Brief = z.infer<typeof cinemaSchema>;
const { ivory, mint, lilac } = palette;
const clamp = (x: number) => Math.max(0, Math.min(1, x));
const ease = (t: number) => t * t * (3 - 2 * t);
const beat = (f: number, start: number, end: number) =>
  ease(clamp((f - start) / (end - start)));
const enter = (f: number, start: number, d = 15) => {
  const x = clamp((f - start) / d) - 1;
  return 1 + 2.38 * x * x * x + 1.38 * x * x;
};
const center: React.CSSProperties = {
  display: 'flex',
  alignItems: 'center',
  justifyContent: 'center',
};
const glass: React.CSSProperties = {
  background:
    'linear-gradient(135deg,#575465f7,#201f2afb 41%,#16141efc 75%,#33303d)',
  border: '2px solid #ffffff69',
  boxShadow:
    'inset 1px 2px 2px #fff6, inset -1px -2px 3px #ffffff26, 0 28px 68px #08051959',
};
const Plane = ({ size }: { size: number }) => (
  <svg width={size} height={size} viewBox="0 0 80 80">
    <circle r="40" cx="40" cy="40" fill="#26a7ea" />
    <path
      fill="white"
      d="M14 39 62 19Q66 18 65 23L57 60Q56 64 52 62L35 50Q32 48 36 44L54 28Q55 26 52 28L28 45Q26 46 24 45L14 42Q10 41 14 39"
    />
  </svg>
);
const Check = ({ size }: { size: number }) => (
  <svg width={size} height={size} viewBox="0 0 80 80">
    <path
      d="M16 41 33 57 65 23"
      fill="none"
      stroke="currentColor"
      strokeWidth={10}
      strokeLinecap="round"
      strokeLinejoin="round"
    />
  </svg>
);
const label: React.CSSProperties = {
  fontSize: 25,
  letterSpacing: 4,
  fontWeight: 800,
};
const Hero = ({ f }: { f: number }) => {
  const last = f >= 247,
    t = last ? f - 218 : f;
  const fade =
    beat(t, last ? 35 : 40, last ? 42 : 49) *
    (1 - beat(t, last ? 62 : 92, last ? 68 : 102));
  const swipe = beat(t, 91, 104);
  return (
    <>
      <Img
        src={staticFile('cinema/' + f + '.png')}
        style={{ position: 'absolute', width: '100%', mixBlendMode: 'screen' }}
      />
      <AbsoluteFill
        style={{
          opacity: fade,
          alignItems: 'center',
          transform: 'translateX(' + -1350 * swipe + 'px)',
        }}
      >
        <div
          style={{ marginTop: 84, transform: 'scale(' + enter(t, 28) + ')' }}
        >
          <Detail name="logo" width={190} />
        </div>
        <div
          style={{
            display: 'flex',
            gap: 35,
            marginTop: 23,
            fontSize: 159,
            letterSpacing: -12,
            lineHeight: 1.15,
          }}
        >
          {(last ? ['Your', 'call.'] : ['Meet', 'LEO.']).map((word, i) => {
            const k = enter(t, (last ? 33 : 38) + 3 * i, 13);
            return (
              <span
                key={word}
                style={{
                  color: i ? lilac : ivory,
                  opacity: clamp(k),
                  transform:
                    'translateY(' +
                    (1 - k) * 122 +
                    'px) rotate(' +
                    (1 - k) * 8 +
                    'deg)',
                }}
              >
                {word}
              </span>
            );
          })}
        </div>
        {!last && (
          <div
            style={{
              marginTop: 22,
              fontSize: 44,
              letterSpacing: -1.6,
              fontWeight: 600,
              opacity: beat(t, 48, 59),
              transform: 'translateY(' + (1 - enter(t, 47)) * 28 + 'px)',
            }}
          >
            Approvals in Telegram
          </div>
        )}
      </AbsoluteFill>
    </>
  );
};
const Input = () => (
  <div
    style={{
      position: 'absolute',
      bottom: 60,
      left: 35,
      width: 496,
      height: 82,
      background: '#ffffff13',
      borderRadius: 70,
      display: 'flex',
      alignItems: 'center',
      padding: '0 27px',
      color: '#b5b4c6',
      fontWeight: 600,
      fontSize: 29,
      justifyContent: 'space-between',
    }}
  >
    <span>Message</span>
    <Plane size={54} />
  </div>
);
const Phone = ({ f, request }: { f: number; request: string }) => {
  const fly = beat(f, 94, 113),
    push = beat(f, 134, 161),
    zoom = beat(f, 166, 187);
  const turn = 1 - fly,
    leave = beat(f, 243, 260);
  const x = 1270 * turn + 215 * (1 - push) - 160 * zoom - 1350 * leave;
  const spin = -19 * turn + 9 - 16 * push + 12 * zoom;
  const bubble = enter(f, 139, 13);
  return (
    <div
      style={{
        position: 'absolute',
        width: 620,
        height: 1240,
        left: 290,
        top: 105,
        transform:
          'perspective(2100px) translate(' +
          x +
          'px,' +
          (90 - 130 * push + 90 * zoom) +
          'px) rotateY(' +
          (-29 + 39 * push) +
          'deg) rotateZ(' +
          spin +
          'deg) scale(' +
          (0.79 + 0.49 * push + 0.32 * zoom) +
          ')',
        borderRadius: 106,
        padding: 11,
        background:
          'linear-gradient(125deg,#191828,#e0def0 14%,#2b2835 24%,#17141e 55%,#fff 75%,#353340)',
        boxShadow:
          '-13px 10px 0 #393444,-14px 11px 0 #978ea4, -45px 70px 110px #27143b55',
        filter: 'blur(' + (zoom * 8 + Math.sin(fly * Math.PI) * 5) + 'px)',
      }}
    >
      <div
        style={{
          position: 'relative',
          height: '100%',
          borderRadius: 98,
          border: '16px solid #07070a',
          background:
            'radial-gradient(ellipse at 15% 35%,#3d3054,transparent 64%),linear-gradient(#171424,#201932)',
          overflow: 'hidden',
        }}
      >
        <div style={{ ...center, height: 92 }}>
          <div
            style={{
              width: 184,
              height: 53,
              background: 'black',
              borderRadius: 66,
            }}
          />
        </div>
        <div style={{ ...center, gap: 15, marginTop: 18, fontSize: 31 }}>
          <Plane size={58} /> Telegram
        </div>
        <div style={{ ...center, mixBlendMode: 'screen', marginTop: 64 }}>
          <Detail name="logo" width={194} />
        </div>
        <div
          style={{
            ...center,
            fontWeight: 600,
            fontSize: 25,
            marginTop: 14,
            color: lilac,
          }}
        >
          bot
        </div>
        <div
          style={{
            ...label,
            marginTop: 74,
            textAlign: 'center',
            fontSize: 18,
            color: '#c7bdd8',
          }}
        >
          TODAY
        </div>
        <div
          style={{
            position: 'absolute',
            right: 34,
            top: 477,
            transformOrigin: 'bottom right',
            transform: 'scale(' + bubble + ')',
            padding: '26px 30px',
            fontSize: 42,
            letterSpacing: -1.8,
            borderRadius: '42px 42px 5px 42px',
            background: 'linear-gradient(125deg,#aa73fa,#7052ce)',
            fontWeight: 600,
          }}
        >
          {request}
        </div>
        <div
          style={{
            ...center,
            gap: 10,
            position: 'absolute',
            left: 30,
            top: 619,
            background: '#ffffff22',
            padding: 24,
            borderRadius: 34,
            opacity: beat(f, 151, 156) * (1 - zoom),
          }}
        >
          {[0, 1, 2].map((i) => (
            <span
              key={i}
              style={{
                width: 15,
                height: 15,
                borderRadius: 12,
                background: lilac,
                transform: 'translateY(' + -6 * Math.sin(f * 0.52 - i) + 'px)',
              }}
            />
          ))}
        </div>
        <Input />
      </div>
    </div>
  );
};
const Approval = ({
  f,
  action,
  command,
}: { f: number } & Pick<Brief, 'action' | 'command'>) => {
  const pop = enter(f, 171, 18),
    hit = beat(f, 224, 230),
    exit = beat(f, 244, 260);
  const tap = beat(f, 220, 225) * (1 - beat(f, 225, 229));
  const done = enter(f, 225, 12);
  return (
    <div
      style={{
        ...glass,
        position: 'absolute',
        top: 354,
        left: 144,
        width: 912,
        height: 492,
        borderRadius: 68,
        padding: 53,
        boxSizing: 'border-box',
        transform:
          'perspective(1700px) translate(' +
          -1380 * exit +
          'px,' +
          (1 - pop) * 330 +
          'px) rotateY(' +
          (-25 * (1 - pop) + 5 - 5 * hit) +
          'deg) rotateZ(' +
          (-4 + 4 * hit - 15 * exit) +
          'deg) scale(' +
          pop +
          ')',
      }}
    >
      <div
        style={{
          ...label,
          display: 'flex',
          gap: 18,
          alignItems: 'center',
          color: lilac,
        }}
      >
        <Plane size={47} /> LEO / APPROVAL
      </div>
      <div style={{ fontSize: 65, letterSpacing: -3.6, marginTop: 32 }}>
        {action}
      </div>
      <div
        style={{
          fontFamily: 'monospace',
          fontSize: 39,
          color: '#dfdaeb',
          fontWeight: 500,
          marginTop: 17,
        }}
      >
        <span style={{ color: lilac }}>› </span>
        {command}
      </div>
      <div
        style={{
          display: 'flex',
          gap: 19,
          marginTop: 55,
          fontSize: 39,
          letterSpacing: -1.5,
        }}
      >
        <div
          style={{
            ...center,
            opacity: 1 - hit,
            width: 300,
            height: 107,
            borderRadius: 34,
            background: '#ffffff16',
          }}
        >
          Reject
        </div>
        <div
          style={{
            ...center,
            position: 'absolute',
            right: 55,
            gap: 16,
            width: 470 + 319 * hit,
            height: 107,
            borderRadius: 34,
            color: '#142115',
            background: mint,
            transform: 'scale(' + (1 - 0.065 * tap) + ')',
          }}
        >
          <Check size={52} />
          {hit > 0.5 ? 'Approved' : 'Approve'}
        </div>
      </div>
      {f >= 212 && f < 238 && (
        <div
          style={{
            position: 'absolute',
            top: 352 + 90 * (1 - beat(f, 212, 225)),
            left: 631 + 115 * (1 - beat(f, 212, 225)),
            width: 85,
            height: 85,
            borderRadius: 100,
            border: '5px solid white',
            background: '#ffffff42',
            opacity: beat(f, 212, 220) * (1 - beat(f, 225, 237)),
            transform: 'scale(' + (1 + 3 * done - 0.4 * tap) + ')',
          }}
        />
      )}
    </div>
  );
};
export const Cinema: React.FC<Brief> = ({
  request,
  action,
  command,
  sound,
}) => {
  const f = useCurrentFrame();
  const light = beat(f, 95, 107) * (1 - beat(f, 245, 258)),
    zoom = beat(f, 134, 153),
    pop = beat(f, 169, 181);
  return (
    <AbsoluteFill
      style={{
        background: 'black',
        fontFamily: 'Inter',
        fontWeight: 900,
        color: ivory,
        overflow: 'hidden',
      }}
    >
      {sound && <Audio src={staticFile('cinema/score.wav')} />}
      {(f <= 106 || f >= 247) && <Hero f={f} />}
      {f >= 94 && f <= 260 && (
        <>
          <AbsoluteFill
            style={{
              opacity: light,
              background:
                'radial-gradient(circle at 72% 27%,#fff,#efe7ff 47%,#cfb9fc)',
            }}
          />
          <Phone f={f} request={request} />
          <div
            style={{
              position: 'absolute',
              left: 77,
              top: 440,
              opacity: beat(f, 103, 112) * (1 - zoom),
              transform:
                'translateX(' +
                ((1 - enter(f, 102, 15)) * -470 - zoom * 400) +
                'px)',
              color: '#141119',
              fontSize: 101,
              letterSpacing: -7,
              lineHeight: 1.01,
            }}
          >
            Just
            <br />
            <span style={{ color: '#8038cb' }}>ask.</span>
          </div>
          <AbsoluteFill
            style={{
              opacity: pop * (1 - beat(f, 245, 256)),
              background: 'linear-gradient(#100820c9,#190b2c96)',
            }}
          />
          {f >= 225 &&
            [156, 1044].map((x, i) => (
              <div
                key={x}
                style={{ position: 'absolute', left: x, top: i ? 383 : 785 }}
              >
                <Spark t={f / 30} at={7.5 + i * 0.04} size={302} />
              </div>
            ))}
          {f >= 171 && <Approval f={f} action={action} command={command} />}
          <div
            style={{
              ...label,
              position: 'absolute',
              width: '100%',
              textAlign: 'center',
              top: 1102,
              fontSize: 24,
              color: ivory,
              opacity: light * pop * 0.86,
            }}
          >
            LEO / TELEGRAM DEMO
          </div>
        </>
      )}
    </AbsoluteFill>
  );
};
