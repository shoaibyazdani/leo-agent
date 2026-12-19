import { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';

export function ChatImage({ src, alt, className }: { src: string; alt: string; className: string }) {
  const [open, setOpen] = useState(false);
  const [zoom, setZoom] = useState(false);
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    if (open) dialog.current?.showModal();
  }, [open]);
  return <>
    <button type="button" className="cv-image-open" aria-label={'Open image: ' + alt} onClick={() => { setZoom(false); setOpen(true); }}>
      <img src={src} alt={alt} className={className} />
    </button>
    {open && createPortal(<dialog ref={dialog} className="cv-image-dialog" aria-label={alt} onClose={() => setOpen(false)}>
      <header><span>{alt}</span><button type="button" aria-pressed={zoom} onClick={() => setZoom(!zoom)}>{zoom ? 'Fit to window' : 'Actual size'}</button>
        <button type="button" autoFocus onClick={() => dialog.current?.close()}>Close</button></header>
      <div className="cv-image-stage"><img src={src} alt={alt} data-zoom={zoom} /></div>
    </dialog>, document.body)}
  </>;
}
