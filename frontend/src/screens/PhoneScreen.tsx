import React, { useMemo, useState } from 'react'
import { AlertTriangle, Check, Copy, FileArchive, Lock, Wifi } from 'lucide-react'
import { api } from '../api'
import type { PhoneStatus } from '../types'
import { formatBytes, formatCountdownMMSS, formatMessagesCount } from '../utils'
import { Button, PageHead } from '../components/Parts'

const STEPS = [
  {
    title: 'Откройте камеру на телефоне',
    text: 'Наведите её на QR-код и откройте ссылку в браузере. Приложение ставить не нужно.',
  },
  {
    title: 'Выберите экспорт любого мессенджера',
    text: 'Архив .zip, .txt, .json, .html или .csv из «Файлов» или «Загрузок» (WhatsApp, Telegram, ВКонтакте, Discord, Instagram, Viber и др.). Можно сразу несколько.',
  },
  {
    title: 'Дождитесь отметки',
    text: 'Большие архивы идут частями — не блокируйте экран, пока идёт передача.',
  },
]

function sanitizeQrSvg(raw: string | null | undefined): string | null {
  if (!raw || typeof raw !== 'string') return null
  const trimmed = raw.trim()
  if (!trimmed.startsWith('<svg') || /<script/i.test(trimmed)) return null
  return trimmed
}

export function PhoneScreen({
  phoneStatus,
  expiresIn,
  onStatusUpdate,
  onNotify,
}: {
  phoneStatus: PhoneStatus | null
  expiresIn: number
  onStatusUpdate: (next: PhoneStatus) => void
  onNotify: (text: string, kind?: 'info' | 'success' | 'error') => void
}) {
  const [busy, setBusy] = useState(false)
  const [copied, setCopied] = useState(false)

  const on = Boolean(phoneStatus?.active)
  const interfaces = phoneStatus?.interfaces || []
  const uploads = phoneStatus?.uploads || []
  const safeQr = useMemo(() => sanitizeQrSvg(phoneStatus?.qr_svg), [phoneStatus?.qr_svg])

  const selectedIp = phoneStatus?.ip || interfaces.find((i) => i.is_preferred)?.ip || interfaces[0]?.ip || ''

  async function handleToggle() {
    if (busy) return
    setBusy(true)
    try {
      const next = on ? await api.stopPhone() : await api.startPhone(selectedIp || undefined)
      onStatusUpdate(next)
      if (!on && next.active) {
        onNotify('Приём с телефона включён на 15 минут', 'success')
      } else if (on) {
        onNotify('Приём с телефона остановлен', 'info')
      }
    } catch (err) {
      onNotify((err as Error).message || 'Не удалось переключить приём с телефона', 'error')
    } finally {
      setBusy(false)
    }
  }

  async function handleSelectIp(ip: string) {
    if (!ip || busy) return
    setBusy(true)
    try {
      const next = await api.selectPhoneIp(ip)
      onStatusUpdate(next)
    } catch (err) {
      onNotify((err as Error).message || 'Не удалось сменить сетевой адрес', 'error')
    } finally {
      setBusy(false)
    }
  }

  async function handleCopy() {
    const url = phoneStatus?.url
    if (!url) return
    try {
      await navigator.clipboard.writeText(url)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 2000)
    } catch {
      onNotify('Не удалось скопировать ссылку', 'error')
    }
  }

  return (
    <div className="scroll-thin min-h-0 flex-1 overflow-y-auto">
      <PageHead
        title="Передать с телефона"
        lead="Экспорты WhatsApp, Telegram, ВКонтакте, Discord, Instagram, Viber и других сервисов уходят с iPhone или Android прямо на этот компьютер по домашнему Wi-Fi. С телефона можно только отправить файлы — открыть архив с него нельзя."
        aside={
          <div className="flex flex-wrap items-center gap-3">
            {on && (
              <span className="flex items-center gap-2 text-[13px] text-ok" data-testid="phone-live-status">
                <span className="size-2 rounded-full bg-current" />
                Приём включён · выключится через {formatCountdownMMSS(expiresIn)}
              </span>
            )}
            <Button
              variant={on ? 'line' : 'primary'}
              disabled={busy}
              data-testid="btn-phone-toggle"
              onClick={() => void handleToggle()}
            >
              {on ? 'Выключить приём' : 'Включить приём'}
            </Button>
          </div>
        }
      />

      <div className="mx-auto grid max-w-[1040px] gap-10 px-5 py-8 sm:px-8 md:grid-cols-[minmax(0,320px)_1fr] lg:px-10">
        {/* QR-код (всегда тёмный на белом в обеих темах!) */}
        <div>
          <div className="mx-auto w-full max-w-[320px] bg-sheet p-5 shadow-print">
            {on && safeQr ? (
              <div
                data-testid="phone-qr-box"
                className="aspect-square w-full rounded-md bg-white p-2 [&>svg]:size-full"
                dangerouslySetInnerHTML={{ __html: safeQr }}
              />
            ) : (
              <div className="grid aspect-square place-items-center border border-dashed border-rule-2 px-8 text-center text-[13.5px] leading-relaxed text-ink-3">
                QR-код появится, когда вы включите приём
              </div>
            )}
            <p className="mt-4 text-center font-serif text-[15px] italic text-ink-2">
              {on ? 'Наведите камеру телефона' : 'Ссылка одноразовая, на 15 минут'}
            </p>
          </div>
        </div>

        {/* Шаги и параметры */}
        <div className="min-w-0">
          <ol className="space-y-5">
            {STEPS.map((s, i) => (
              <li key={i} className="flex gap-4">
                <span className="font-serif text-[26px] leading-none text-accent">{i + 1}</span>
                <div className="pt-0.5">
                  <p className="text-[15px] font-medium">{s.title}</p>
                  <p className="mt-0.5 text-[13.5px] leading-relaxed text-ink-2">{s.text}</p>
                </div>
              </li>
            ))}
          </ol>

          <div className="mt-8 space-y-4 border-t border-rule pt-6">
            <div>
              <div className="mb-1.5 text-[12.5px] text-ink-3">Адрес для браузера на телефоне</div>
              <div className="flex gap-2">
                <input
                  readOnly
                  value={on && phoneStatus?.url ? phoneStatus.url : ''}
                  placeholder="Появится после включения"
                  aria-label="Адрес для браузера на телефоне"
                  data-testid="phone-url-input"
                  className="h-10 min-w-0 flex-1 rounded-lg border border-rule bg-sheet px-3 font-mono text-[13px] text-ink outline-none placeholder:font-sans placeholder:text-ink-3"
                />
                <Button
                  variant="line"
                  disabled={!on || !phoneStatus?.url}
                  onClick={() => void handleCopy()}
                  aria-label="Копировать ссылку"
                >
                  {copied ? <Check size={15} /> : <Copy size={15} />}
                  <span className="hidden sm:inline">{copied ? 'Скопировано' : 'Копировать'}</span>
                </Button>
              </div>
            </div>

            <div>
              <div className="mb-1.5 text-[12.5px] text-ink-3">Сеть компьютера</div>
              <label className="flex h-10 items-center gap-2 rounded-lg border border-rule bg-sheet px-3 text-[13.5px]">
                <Wifi size={15} className="shrink-0 text-ink-3" />
                <select
                  value={selectedIp}
                  disabled={!on || busy || interfaces.length === 0}
                  onChange={(e) => void handleSelectIp(e.target.value)}
                  aria-label="Выбор сетевого интерфейса"
                  className="min-w-0 flex-1 bg-transparent text-ink outline-none disabled:opacity-60"
                >
                  {interfaces.length === 0 ? (
                    <option value="">Сетевые адреса не найдены</option>
                  ) : (
                    interfaces.map((iface) => (
                      <option key={iface.ip} value={iface.ip}>
                        {iface.interface || 'Локальная сеть'} — {iface.ip}
                        {iface.is_virtual ? ' (виртуальная сеть)' : ''}
                        {iface.is_preferred ? ' · основной' : ''}
                      </option>
                    ))
                  )}
                </select>
              </label>
            </div>

            <div className="space-y-1.5 text-[12.5px] leading-relaxed text-ink-3">
              <p>
                Нет общего Wi-Fi? Включите на телефоне «Режим модема» и подключите к нему компьютер — мобильный
                интернет не тратится.
              </p>
              <p>
                Если телефон не открывает страницу: убедитесь, что оба устройства в одной сети Wi-Fi, выберите другой
                адрес в списке выше или разрешите «Чат БК» в Брандмауэре Windows для частных сетей.
              </p>
            </div>
          </div>
        </div>
      </div>

      {/* Входящие файлы */}
      <section className="mx-auto max-w-[1040px] px-5 pb-12 sm:px-8 lg:px-10">
        <h2 className="border-b border-rule pb-2 font-serif text-[19px] font-medium">Получено с телефона</h2>
        {uploads.length > 0 ? (
          <ul>
            {uploads.map((u) => (
              <li
                key={u.upload_id}
                className="flex flex-wrap items-center gap-x-4 gap-y-1.5 border-b border-rule py-3.5"
              >
                <FileArchive size={18} strokeWidth={1.6} className="shrink-0 text-ink-3" />
                <span className="min-w-0 flex-1 truncate text-[14px] font-medium">{u.filename}</span>
                {u.total_bytes > 0 && (
                  <span className="text-[13px] text-ink-3">{formatBytes(u.total_bytes)}</span>
                )}
                {u.done && !u.error ? (
                  <span className="flex items-center gap-1.5 text-[13px] text-ok">
                    <Check size={14} strokeWidth={2.2} />
                    {u.result?.added != null
                      ? formatMessagesCount(u.result.added)
                      : u.message || 'Добавлено'}
                  </span>
                ) : u.error ? (
                  <span className="flex items-center gap-1.5 text-[13px] text-accent">
                    <AlertTriangle size={14} /> {u.error}
                  </span>
                ) : (
                  <span className="flex w-44 items-center gap-2 text-[12.5px] text-ink-2">
                    <span className="h-1 flex-1 overflow-hidden rounded-full bg-sheet-2">
                      <span
                        className="block h-full bg-accent transition-[width] duration-150"
                        style={{ width: `${Math.max(4, Math.min(100, u.percent || 0))}%` }}
                      />
                    </span>
                    <span className="w-10 text-right">{u.percent}%</span>
                  </span>
                )}
              </li>
            ))}
          </ul>
        ) : (
          <p className="flex items-center gap-2 py-5 text-[13.5px] text-ink-3">
            <Lock size={14} className="shrink-0" />
            Пока ничего. Файлы попадут сразу в архив и не останутся в папке загрузок.
          </p>
        )}
      </section>
    </div>
  )
}
