/* Renderer entry: mounts the LEO Agent shell.
 *
 * The shell and its views are React 19; the Liquid Glass components are
 * vendored verbatim under src/components/liquid-glass (MIT, see its LICENSE)
 * and import through the "@/..." alias. The compiled stylesheet is loaded by
 * index.html, not imported here: Tailwind 4 compiles it through its own CLI.
 */

import '../../static/ui/approvals.js';
import '../../static/ui/conversation/model-picker.js';
import { createRoot } from 'react-dom/client';
import { Shell } from '@/shell/Shell';

const host = document.getElementById('root');
if (host) createRoot(host).render(<Shell />);
