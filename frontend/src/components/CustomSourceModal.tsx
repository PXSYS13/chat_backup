import React, { useEffect, useState } from 'react'
import { Check, X } from 'lucide-react'
import { api } from '../api'
import { CUSTOM_SWATCHES, type CustomSwatch } from '../platforms'
import type { PlatformMeta } from '../types'
import { Button, SourceMark } from './Parts'

const CYR_MAP: Record<string, string> = {
  а: 'a', б: 'b', в: 'v', г: 'g', д: 'd', е: 'e', ё: 'e', ж: 'zh', з: 'z',
  и: 'i', й: 'y', к: 'k', л: 'l', м: 'm', н: 'n', о: 'o', п: 'p', р: 'r',
  с: 's', т: 't', у: 'u', ф: 'f', х: 'h', ц: 'ts', ч: 'ch', ш: 'sh', щ: 'sch',
  ъ: '', ы: 'y', ь: '', э: 'e', ю: 'yu', я: 'ya',
}

function slugifyName(name: string): string {
  const lower = name.trim().toLowerCase()
  let out = ''
  for (const ch of lower) {
    if (ch in CYR_MAP) out += CYR_MAP[ch]
    else if (/[a-z0-9]/.test(ch)) out += ch
    else if (/[\s_-]/.test(ch)) out += '_'
  }
  return out.replace(/_+/g, '_').replace(/^_+|_+$/g, '').slice(0, 32)
}

function deriveShortLabel(name: string): string {
  const words = name.trim().split(/\s+/).filter(Boolean)
  if (words.length >= 2) {
    return (Array.from(words[0])[0] + Array.from(words[1])[0]).toUpperCase()
  }
  return Array.from(name.trim()).slice(0, 3).join('').toUpperCase()
}

const CATEGORIES = [
  { id: 'messenger', label: 'Мессенджер' },
  { id: 'social', label: 'Соцсеть' },
  { id: 'work', label: 'Рабочий чат' },
  { id: 'custom', label: 'Другое' },
]

export function CustomSourceModal({
  open,
  onClose,
  onCreated,
}: {
  open: boolean
  onClose: () => void
  onCreated: (platform: PlatformMeta) => void
}) {
  const [displayName, setDisplayName] = useState('')
  const [slugPart, setSlugPart] = useState('')
  const [slugTouched, setSlugTouched] = useState(false)
  const [shortLabel, setShortLabel] = useState('')
  const [shortTouched, setShortTouched] = useState(false)
  const [category, setCategory] = useState('custom')
  const [swatch, setSwatch] = useState<CustomSwatch>(CUSTOM_SWATCHES[0])
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    if (!open) return
    setDisplayName('')
    setSlugPart('')
    setSlugTouched(false)
    setShortLabel('')
    setShortTouched(false)
    setCategory('custom')
    setSwatch(CUSTOM_SWATCHES[0])
    setError(null)
    setSubmitting(false)
  }, [open])

  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !submitting) onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open, submitting, onClose])

  if (!open) return null

  const normalizedSlugPart = slugifyName(slugPart || displayName) || 'source'
  const fullSlug = `custom:${normalizedSlugPart}`
  const previewShort = (shortLabel.trim() || deriveShortLabel(displayName) || 'SRC').slice(0, 4)

  const previewMeta: PlatformMeta = {
    slug: fullSlug,
    display_name: displayName.trim() || 'Новый источник',
    short_label: previewShort,
    color_light: swatch.colorLight,
    color_dark: swatch.colorDark,
    soft_light: swatch.softLight,
    soft_dark: swatch.softDark,
    category,
    is_custom: true,
  }

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault()
    const cleanName = displayName.trim()
    if (!cleanName) {
      setError('Укажите название источника')
      return
    }
    const cleanSlugPart = slugifyName(slugPart || cleanName)
    if (!cleanSlugPart) {
      setError('Укажите корректный идентификатор (латинские буквы или цифры)')
      return
    }
    setSubmitting(true)
    setError(null)
    try {
      const res = await api.createCustomPlatform({
        slug: `custom:${cleanSlugPart}`,
        display_name: cleanName,
        short_label: previewShort,
        color_light: swatch.colorLight,
        color_dark: swatch.colorDark,
        category,
      })
      onCreated(res.platform)
      onClose()
    } catch (err) {
      setError((err as Error).message || 'Не удалось создать источник')
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="custom-source-modal-title"
      onClick={(e) => {
        if (e.target === e.currentTarget && !submitting) onClose()
      }}
      className="cbk-fade-in fixed inset-0 z-50 grid place-items-center bg-black/45 p-4 backdrop-blur-[2px]"
    >
      <div className="cbk-zoom-in w-full max-w-[480px] rounded-2xl border border-rule bg-sheet text-ink shadow-print">
        <div className="flex items-start justify-between gap-4 border-b border-rule px-6 py-5">
          <div>
            <h2 id="custom-source-modal-title" className="font-serif text-[22px] leading-tight font-medium">
              Свой источник переписок
            </h2>
            <p className="mt-1 text-[13px] text-ink-2">
              Для любого мессенджера, форума, CRM или корпоративного чата.
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            disabled={submitting}
            aria-label="Закрыть"
            className="grid size-8 shrink-0 cursor-pointer place-items-center rounded-full text-ink-3 transition-colors hover:bg-sheet-2 hover:text-ink"
          >
            <X size={17} />
          </button>
        </div>

        <form onSubmit={handleSubmit} className="space-y-5 px-6 py-5">
          <div>
            <label className="block">
              <span className="text-[12.5px] font-medium text-ink-2">Название</span>
              <input
                autoFocus
                value={displayName}
                onChange={(e) => {
                  const val = e.target.value
                  setDisplayName(val)
                  if (!slugTouched) setSlugPart(slugifyName(val))
                  if (!shortTouched) setShortLabel(deriveShortLabel(val))
                  if (error) setError(null)
                }}
                placeholder="Например: ICQ, Mattermost, Skype, Рабочий чат"
                className="mt-1.5 h-10 w-full rounded-lg border border-rule bg-paper px-3 text-[14px] text-ink outline-none focus:border-accent placeholder:text-ink-3"
              />
            </label>
          </div>

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-[1fr_110px]">
            <label className="block">
              <span className="text-[12.5px] font-medium text-ink-2">Идентификатор</span>
              <div className="mt-1.5 flex h-10 items-center rounded-lg border border-rule bg-paper px-3 focus-within:border-accent">
                <span className="font-mono text-[12.5px] text-ink-3 select-none">custom:</span>
                <input
                  value={slugPart}
                  onChange={(e) => {
                    setSlugTouched(true)
                    setSlugPart(e.target.value)
                  }}
                  placeholder="mattermost"
                  className="min-w-0 flex-1 bg-transparent font-mono text-[13px] text-ink outline-none placeholder:text-ink-3"
                />
              </div>
            </label>

            <label className="block">
              <span className="text-[12.5px] font-medium text-ink-2">Кратко</span>
              <input
                value={shortLabel}
                maxLength={4}
                onChange={(e) => {
                  setShortTouched(true)
                  setShortLabel(e.target.value.toUpperCase())
                }}
                placeholder="MM"
                className="mt-1.5 h-10 w-full rounded-lg border border-rule bg-paper px-3 font-mono text-[13px] uppercase text-ink outline-none focus:border-accent placeholder:text-ink-3"
              />
            </label>
          </div>

          <div>
            <span className="text-[12.5px] font-medium text-ink-2">Категория</span>
            <div className="mt-1.5 flex flex-wrap gap-1.5">
              {CATEGORIES.map((c) => (
                <button
                  key={c.id}
                  type="button"
                  onClick={() => setCategory(c.id)}
                  className={`cursor-pointer rounded-full border px-3 py-1 text-[12.5px] transition-colors ${
                    category === c.id
                      ? 'border-accent bg-accent-soft font-medium text-accent'
                      : 'border-rule text-ink-2 hover:border-rule-2 hover:text-ink'
                  }`}
                >
                  {c.label}
                </button>
              ))}
            </div>
          </div>

          <div>
            <span className="text-[12.5px] font-medium text-ink-2">Оттенок метки</span>
            <div className="mt-2 grid grid-cols-4 gap-2">
              {CUSTOM_SWATCHES.map((sw) => {
                const selected = sw.id === swatch.id
                return (
                  <button
                    key={sw.id}
                    type="button"
                    onClick={() => setSwatch(sw)}
                    className={`flex cursor-pointer items-center gap-2 rounded-lg border px-2.5 py-2 text-left text-[12.5px] transition-colors ${
                      selected
                        ? 'border-accent bg-accent-soft/40 font-medium text-ink'
                        : 'border-rule bg-paper text-ink-2 hover:border-rule-2 hover:text-ink'
                    }`}
                  >
                    <span
                      className="grid size-4 shrink-0 place-items-center rounded-full"
                      style={{ backgroundColor: sw.colorLight }}
                    >
                      {selected && <Check size={10} strokeWidth={3} className="text-white" />}
                    </span>
                    <span className="truncate">{sw.label}</span>
                  </button>
                )
              })}
            </div>
          </div>

          {/* Живое превью */}
          <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-rule bg-paper px-4 py-3">
            <span className="text-[12px] text-ink-3">Как будет выглядеть:</span>
            <div className="flex items-center gap-3">
              <SourceMark source={fullSlug} customPlatforms={[previewMeta]} showDot />
              <SourceMark source={fullSlug} customPlatforms={[previewMeta]} variant="pill" showDot />
              <SourceMark source={fullSlug} customPlatforms={[previewMeta]} variant="pill" compact />
            </div>
          </div>

          {error && (
            <p role="alert" className="text-[13px] text-accent">
              {error}
            </p>
          )}

          <div className="flex justify-end gap-2 border-t border-rule pt-4">
            <Button variant="quiet" onClick={onClose} disabled={submitting}>
              Отмена
            </Button>
            <Button type="submit" disabled={submitting || !displayName.trim()}>
              {submitting ? 'Сохраняем…' : 'Создать источник'}
            </Button>
          </div>
        </form>
      </div>
    </div>
  )
}
