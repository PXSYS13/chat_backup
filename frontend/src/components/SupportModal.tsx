import React, { useEffect, useState } from 'react'
import { Check, Copy, ExternalLink, Heart, X } from 'lucide-react'
import {
  DALINK_URL,
  disableSupportPromptForever,
  GITHUB_URL,
  readSupportPromptState,
  SNOOZE_SUPPORTED_DAYS,
  snoozeSupportPrompt,
  type SupportPromptState,
  TELEGRAM_URL,
} from './SupportPrompt'

export function SupportModal({
  open,
  onClose,
  onStateChange,
}: {
  open: boolean
  onClose: () => void
  onStateChange?: (next: SupportPromptState) => void
}) {
  const [copied, setCopied] = useState(false)
  const [remindersEnabled, setRemindersEnabled] = useState(true)

  useEffect(() => {
    if (!open) return
    setCopied(false)
    const st = readSupportPromptState()
    setRemindersEnabled(!st.never)
  }, [open])

  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault()
        onClose()
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open, onClose])

  if (!open) return null

  async function handleCopyLink() {
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        await navigator.clipboard.writeText(DALINK_URL)
      } else {
        const ta = document.createElement('textarea')
        ta.value = DALINK_URL
        ta.setAttribute('readonly', '')
        ta.style.position = 'fixed'
        ta.style.opacity = '0'
        document.body.appendChild(ta)
        ta.select()
        document.execCommand('copy')
        ta.remove()
      }
      setCopied(true)
      window.setTimeout(() => setCopied(false), 2000)
    } catch {
      // ignore clipboard errors
    }
  }

  function handleDonateClick() {
    const next = snoozeSupportPrompt(SNOOZE_SUPPORTED_DAYS)
    onStateChange?.(next)
  }

  function handleToggleReminders(checked: boolean) {
    setRemindersEnabled(checked)
    const next = disableSupportPromptForever(!checked)
    onStateChange?.(next)
  }

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="support-modal-title"
      data-testid="support-modal"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose()
      }}
      className="cbk-fade-in fixed inset-0 z-50 grid place-items-center bg-black/45 p-4 backdrop-blur-[2px]"
    >
      <div className="cbk-zoom-in w-full max-w-[456px] overflow-hidden rounded-2xl border border-rule bg-sheet text-ink shadow-print">
        <div className="px-6 pt-6 pb-5">
          <div className="flex items-start justify-between gap-4">
            <span
              aria-hidden="true"
              className="grid size-11 shrink-0 place-items-center rounded-xl bg-accent-soft text-accent"
            >
              <Heart size={20} strokeWidth={1.8} />
            </span>
            <button
              type="button"
              onClick={onClose}
              data-testid="support-modal-close"
              aria-label="Закрыть окно поддержки"
              className="grid size-8 shrink-0 cursor-pointer place-items-center rounded-full text-ink-3 transition-colors duration-150 hover:bg-sheet-2 hover:text-ink"
            >
              <X size={17} />
            </button>
          </div>

          <h2
            id="support-modal-title"
            className="mt-4 font-serif text-[24px] leading-tight font-medium tracking-tight text-ink"
          >
            Поддержать «Чат БК»
          </h2>
          <p className="mt-2.5 text-[14px] leading-relaxed text-ink-2">
            «Чат БК» — бесплатная локальная программа с открытым кодом: без рекламы, облаков и подписок. Ваша
            поддержка помогает добавлять новые соцсети, развивать автобэкапы и сохранять архивы надёжными.
          </p>

          <div className="mt-6 flex flex-col gap-2.5">
            <a
              href={DALINK_URL}
              target="_blank"
              rel="noopener noreferrer"
              data-testid="support-dalink-btn"
              onClick={handleDonateClick}
              className="inline-flex h-11 w-full cursor-pointer items-center justify-center gap-2 rounded-lg bg-accent px-4 text-[14.5px] font-medium whitespace-nowrap text-accent-ink transition-[filter,transform] duration-150 ease-out hover:brightness-110 active:scale-[0.98]"
            >
              <Heart size={16} strokeWidth={1.9} />
              <span>Поддержать через DaLink</span>
              <ExternalLink size={14} className="opacity-80" />
            </a>

            <button
              type="button"
              onClick={() => void handleCopyLink()}
              data-testid="support-copy-btn"
              className="inline-flex h-10 w-full cursor-pointer items-center justify-center gap-2 rounded-lg border border-rule-2 px-4 text-[13.5px] font-medium text-ink transition-colors duration-150 hover:bg-sheet-2 active:scale-[0.98]"
            >
              {copied ? <Check size={15} className="text-ok" /> : <Copy size={15} className="text-ink-3" />}
              <span>{copied ? 'Скопировано' : 'Скопировать ссылку'}</span>
            </button>

            <div className="pt-0.5 text-center font-mono text-[11.5px] text-ink-3 select-all">
              dalink.to/davronsvv
            </div>
          </div>
        </div>

        <footer className="border-t border-rule bg-paper/70 px-6 py-4">
          <label className="flex cursor-pointer items-center justify-between gap-3 text-[12.5px] text-ink-2">
            <span>Мягкие напоминания в приложении</span>
            <input
              type="checkbox"
              checked={remindersEnabled}
              data-testid="support-reminders-toggle"
              onChange={(e) => handleToggleReminders(e.target.checked)}
              className="size-4 cursor-pointer accent-[var(--accent)]"
            />
          </label>

          <div className="mt-3 flex flex-wrap items-center justify-between gap-2 border-t border-rule pt-3 text-[12px] text-ink-3">
            <span>Связь и исходный код</span>
            <div className="flex items-center gap-3">
              <a
                href={TELEGRAM_URL}
                target="_blank"
                rel="noopener noreferrer"
                className="underline-offset-4 transition-colors hover:text-accent hover:underline"
              >
                @davronsv
              </a>
              <span aria-hidden="true">·</span>
              <a
                href={GITHUB_URL}
                target="_blank"
                rel="noopener noreferrer"
                className="underline-offset-4 transition-colors hover:text-accent hover:underline"
              >
                GitHub
              </a>
            </div>
          </div>
        </footer>
      </div>
    </div>
  )
}
