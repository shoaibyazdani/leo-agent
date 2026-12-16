/* Independent post-build check used by CI and packaging:
 * exits non-zero unless every required renderer artifact exists and is
 * non-empty, and prints the manifest. Run from the desktop directory:
 *
 *   node test/assert-outputs.mjs
 */

import { verifyOutputs } from '../build.mjs';

verifyOutputs();
