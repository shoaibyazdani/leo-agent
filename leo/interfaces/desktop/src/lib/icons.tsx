/* Icon set for the shell and views: Hugeicons (line style), sized in em so an
 * icon follows the text it sits beside. Names are mapped once here so views
 * never import an icon package directly. */

import { HugeiconsIcon } from '@hugeicons/react';
import {
  AiChat01Icon,
  AiSearchIcon,
  Alert02Icon,
  ArrowDown01Icon,
  ArrowLeft01Icon,
  ArrowRight01Icon,
  ArrowUp01Icon,
  Attachment01Icon,
  Cancel01Icon,
  CheckmarkCircle02Icon,
  Clock01Icon,
  Copy01Icon,
  CpuIcon,
  Delete02Icon,
  Download01Icon,
  FilterIcon,
  InformationCircleIcon,
  Key01Icon,
  Layers01Icon,
  Link01Icon,
  Loading03Icon,
  LockIcon,
  Menu01Icon,
  Mic01Icon,
  Moon02Icon,
  MoreHorizontalIcon,
  Notification01Icon,
  PlayIcon,
  PlusSignIcon,
  PuzzleIcon,
  RefreshIcon,
  Robot01Icon,
  Settings02Icon,
  Shield01Icon,
  SidebarLeftIcon,
  SparklesIcon,
  StopIcon,
  Sun03Icon,
  Task01Icon,
  ToolsIcon,
  Upload01Icon,
  UserGroupIcon,
  Wrench01Icon,
} from '@hugeicons/core-free-icons';

const ICONS = {
  chat: AiChat01Icon,
  tasks: Task01Icon,
  agents: Robot01Icon,
  skills: SparklesIcon,
  memory: Layers01Icon,
  models: CpuIcon,
  tools: ToolsIcon,
  approvals: Shield01Icon,
  integrations: PuzzleIcon,
  events: Notification01Icon,
  settings: Settings02Icon,
  plus: PlusSignIcon,
  send: ArrowUp01Icon,
  stop: StopIcon,
  search: AiSearchIcon,
  filter: FilterIcon,
  refresh: RefreshIcon,
  'chevron-down': ArrowDown01Icon,
  'chevron-right': ArrowRight01Icon,
  'chevron-left': ArrowLeft01Icon,
  close: Cancel01Icon,
  check: CheckmarkCircle02Icon,
  alert: Alert02Icon,
  info: InformationCircleIcon,
  warning: Alert02Icon,
  copy: Copy01Icon,
  trash: Delete02Icon,
  play: PlayIcon,
  download: Download01Icon,
  upload: Upload01Icon,
  link: Link01Icon,
  lock: LockIcon,
  key: Key01Icon,
  sidebar: SidebarLeftIcon,
  menu: Menu01Icon,
  sun: Sun03Icon,
  moon: Moon02Icon,
  monitor: CpuIcon,
  clock: Clock01Icon,
  spinner: Loading03Icon,
  paperclip: Attachment01Icon,
  mic: Mic01Icon,
  more: MoreHorizontalIcon,
  users: UserGroupIcon,
  wrench: Wrench01Icon,
} as const;

export type IconName = keyof typeof ICONS;

/** True when the name is part of the set (views degrade to no icon otherwise). */
export function hasIcon(name: string): name is IconName {
  return name in ICONS;
}

export function Icon({ name, size = '1em', className = '', strokeWidth = 1.75 }: { name: IconName; size?: number | string; className?: string; strokeWidth?: number }) {
  return <HugeiconsIcon icon={ICONS[name]} size={size} strokeWidth={strokeWidth} className={className} aria-hidden />;
}
