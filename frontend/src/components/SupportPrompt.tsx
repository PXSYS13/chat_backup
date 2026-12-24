import React from 'react'
import { ExternalLink, Heart, X } from 'lucide-react'

export const DALINK_URL = 'https://dalink.to/davronsvv'
export const TELEGRAM_URL = 'https://t.me/davronsv'
export const GITHUB_URL = 'https://github.com/PXSYS13/chat_backup'

export const SUPPORT_STORAGE_KEY = 'chatbk_support_prompt_v1'
export const SNOOZE_LATER_DAYS = 14
export const SNOOZE_SUPPORTED_DAYS = 90
const DAY_MS = 24 * 60 * 60 * 1000

export interface SupportPromptState {
  never?: boolean
  snoozeUntil?: number
  sessions?: number
  lastShownAt?: number
}

export function readSupportPromptState(): SupportPromptState {
  try {
    const raw = localStorage.getItem(SUPPORT_STORAGE_KEY)
    if (!raw) return {}
    const parsed = JSON.parse(raw)
    if (parsed && typeof parsed === 'object') {
      return parsed as SupportPromptState
    }
  } catch {
    // ignore storage / parse errors
  }
  return {}
}

export function writeSupportPromptState(patch: Partial<SupportPromptState>): SupportPromptState {
  const next: SupportPromptState = { ...readSupportPromptState(), ...patch }
  try {
    localStorage.setItem(SUPPORT_STORAGE_KEY, JSON.stringify(next))
  } catch {
    // ignore storage errors
  }
  return next
}

export function recordSupportVisit(): SupportPromptState {
  const cur = readSupportPromptState()
  const nextSessions = (typeof cur.sessions === 'number' && Number.isFinite(cur.sessions) ? cur.sessions : 0) + 1
  return writeSupportPromptState({ sessions: nextSessions })
}

export function canShowSupportPrompt(state?: SupportPromptState): boolean {
  const st = state ?? readSupportPromptState()
  if (st.never) return false
  const until = typeof st.snoozeUntil === 'number' && Number.isFinite(st.snoozeUntil) ? st.snoozeUntil : 0
  return Date.now() >= until
}

export function snoozeSupportPrompt(days: number): SupportPromptState {
  const now = Date.now()
  return writeSupportPromptState({
    snoozeUntil: now + Math.max(1, days) * DAY_MS,
    lastShownAt: now,
  })
}

export function disableSupportPromptForever(never: boolean): SupportPromptState {
  if (never) {
    return writeSupportPromptState({ never: true })
  }
  return writeSupportPromptState({ never: false, snoozeUntil: 0 })
}

export type SupportPromptReason = 'import' | 'export' | 'visits'

export function SupportPrompt({
  visible,
  reason = 'visits',
  onSupported,
  onLater,
  onNever,
  onOpenModal,
}: {
  visible: boolean
  reason?: SupportPromptReason
  onSupported: () => void
  onLater: () => void
  onNever: () => void
  onOpenModal?: () => void
}) {
  if (!visible) return null

  const title =
    reason === 'export'
      ? 'Архив сохранён'
      : reason === 'import'
        ? 'Переписка в архиве'
        : 'Нравится «Чат БК»?'

  return (
    <aside
      role="region"
      aria-label="Поддержать проект"
      data-testid="support-prompt"
      className="cbk-toast-in pointer-events-auto fixed right-5 bottom-5 z-40 w-[min(calc(100vw-2.5rem),340px)] rounded-2xl border border-rule bg-sheet p-4 text-ink shadow-print"
    >
      <div className="flex items-start gap-3">
        <span
          aria-hidden="true"
          className="grid size-8 shrink-0 place-items-center rounded-xl bg-accent-soft text-accent"
        >
          <Heart size={15} strokeWidth={1.9} />
        </span>

        <div className="min-w-0 flex-1">
          <div className="flex items-start justify-between gap-2">
            <h3 className="font-serif text-[16.5px] leading-snug font-medium text-ink">{title}</h3>
            <button
              type="button"
              onClick={onLater}
              data-testid="support-prompt-close"
              aria-label="Закрыть напоминание"
              title="Напомнить позже"
              className="-mt-1 -mr-1 grid size-7 shrink-0 cursor-pointer place-items-center rounded-full text-ink-3 transition-colors duration-150 hover:bg-sheet-2 hover:text-ink"
            >
              <X size={14} />
            </button>
          </div>

          <p className="mt-1 text-[12.5px] leading-relaxed text-ink-2">
            Программа бесплатна и работает только на этом компьютере — без рекламы и облаков. Если «Чат БК» помогает
            беречь важные переписки, можно поддержать автора.
          </p>

          <div className="mt-3.5 flex flex-wrap items-center gap-2">
            <a
              href={DALINK_URL}
              target="_blank"
              rel="noopener noreferrer"
              data-testid="support-prompt-dalink"
              onClick={onSupported}
              className="inline-flex h-8 shrink-0 cursor-pointer items-center justify-center gap-1.5 rounded-lg bg-accent px-3 text-[12.5px] font-medium whitespace-nowrap text-accent-ink transition-[filter,transform] duration-150 ease-out hover:brightness-110 active:scale-[0.98]"
            >
              <span>Поддержать · DaLink</span>
              <ExternalLink size={12} className="opacity-85" />
            </a>
            <button
              type="button"
              onClick={onLater}
              data-testid="support-prompt-later"
              className="inline-flex h-8 shrink-0 cursor-pointer items-center justify-center rounded-lg border border-rule-2 px-3 text-[12.5px] font-medium text-ink transition-colors duration-150 hover:bg-sheet-2"
            >
              Позже
            </button>
          </div>

          <div className="mt-2.5 flex items-center justify-between gap-3 text-[11.5px] text-ink-3">
            <button
              type="button"
              onClick={onNever}
              data-testid="support-prompt-never"
              className="cursor-pointer underline-offset-4 transition-colors hover:text-ink hover:underline"
            >
              Не показывать
            </button>
            {onOpenModal && (
              <button
                type="button"
                onClick={onOpenModal}
                className="cursor-pointer underline-offset-4 transition-colors hover:text-accent hover:underline"
              >
                Подробнее
              </button>
            )}
          </div>
        </div>
      </div>
    </aside>
  )
}
