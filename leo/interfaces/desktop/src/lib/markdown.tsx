import { ChatImage } from '@/components/ChatImage';
/* Markdown-lite for untrusted text, as React nodes.
 *
 * Supports paragraphs, fenced code blocks, inline code, bold, italic and
 * http(s) links. Everything is built as React elements with plain-string
 * children: no HTML is ever parsed or injected, so model or tool output can
 * never become markup.
 */

import { Fragment, type ReactNode } from 'react';

type Segment = { type: 'prose'; lines: string[] } | { type: 'code'; lang: string; lines: string[] };

const FENCE = /^```([\w.+-]*)\s*$/;

function segmentsOf(source: string): Segment[] {
  const segments: Segment[] = [];
  let prose: string[] = [];
  let code: Segment & { type: 'code' } | null = null;
  for (const line of source.split('\n')) {
    const match = FENCE.exec(line.trim());
    if (code === null && match) {
      if (prose.length) segments.push({ type: 'prose', lines: prose });
      prose = [];
      code = { type: 'code', lang: match[1] || '', lines: [] };
    } else if (code !== null && match) {
      segments.push(code);
      code = null;
    } else if (code !== null) {
      code.lines.push(line);
    } else {
      prose.push(line);
    }
  }
  if (code !== null) segments.push(code); // unterminated fence: render as code
  if (prose.length) segments.push({ type: 'prose', lines: prose });
  return segments;
}

/** Inline markdown over plain text, as React nodes (links only http/https). */
function inline(text: string, keyBase: string): ReactNode[] {
  const out: ReactNode[] = [];
  // Ordered alternation: code spans first, then links, then emphasis, so a
  // marker inside one construct is never re-read by another.
  const pattern = /`([^`\n]+)`|\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)|\*\*([^*\n]+)\*\*|__([^_\n]+)__|\*([^*\n]+)\*|_([^_\n]+)_|!\[([^\]\n]*)\]\((\/(?:attachments|artifacts)\/[A-Za-z0-9_-]+\/content)\)/g;
  let last = 0;
  let match: RegExpExecArray | null;
  let i = 0;
  while ((match = pattern.exec(text)) !== null) {
    if (match.index > last) out.push(text.slice(last, match.index));
    const key = `${keyBase}-${i++}`;
    if (match[1] !== undefined) out.push(<code key={key}>{match[1]}</code>);
    else if (match[2] !== undefined && match[3] !== undefined)
      out.push(
        <a key={key} href={match[3]} rel="noopener noreferrer" target="_blank">
          {match[2]}
        </a>,
      );
    else if (match[4] !== undefined) out.push(<strong key={key}>{match[4]}</strong>);
    else if (match[5] !== undefined) out.push(<strong key={key}>{match[5]}</strong>);
    else if (match[6] !== undefined) out.push(<em key={key}>{match[6]}</em>);
    else if (match[7] !== undefined) out.push(<em key={key}>{match[7]}</em>);
    else if (match[9]) out.push(<ChatImage key={key} className="cv-message-image" src={match[9]} alt={match[8] || 'Image from LEO'} />);
    last = pattern.lastIndex;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

/** Render untrusted text as a safe React tree. */
export function MarkdownLite({ text }: { text: string }) {
  const source = String(text ?? '').replace(/\r\n/g, '\n');
  const segments = segmentsOf(source);
  return (
    <>
      {segments.map((segment, si) => {
        if (segment.type === 'code') {
          return (
            <pre key={si} className="md-code">
              <code className={segment.lang ? `language-${segment.lang}` : undefined}>{segment.lines.join('\n')}</code>
            </pre>
          );
        }
        const blocks = segment.lines.join('\n').split(/\n{2,}/);
        return (
          <Fragment key={si}>
            {blocks.map((block, bi) => {
              const trimmed = block.trim();
              if (!trimmed) return null;
              // Line breaks inside a paragraph stay breaks.
              const lines = trimmed.split('\n');
              return (
                <p key={bi}>
                  {lines.map((line, li) => (
                    <Fragment key={li}>
                      {li > 0 && <br />}
                      {inline(line, `${si}-${bi}-${li}`)}
                    </Fragment>
                  ))}
                </p>
              );
            })}
          </Fragment>
        );
      })}
    </>
  );
}
