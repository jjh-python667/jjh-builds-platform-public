import * as Dialog from "@radix-ui/react-dialog";
import * as Dropdown from "@radix-ui/react-dropdown-menu";
import * as Select from "@radix-ui/react-select";
import { AlertCircle, ArrowRight, Check, ChevronDown, CircleHelp, LoaderCircle, MoreHorizontal, X } from "lucide-react";
import type { ButtonHTMLAttributes, ReactNode } from "react";

function portalHost() {
  return document.querySelector<HTMLElement>(".apex-workshop");
}

export function Button({ children, className = "", tone = "secondary", type = "button", ...props }:
  ButtonHTMLAttributes<HTMLButtonElement> & { tone?: "primary" | "secondary" | "quiet" | "danger" }) {
  return <button type={type} className={"button button-" + tone + " " + className} {...props}>{children}</button>;
}

export function ButtonLink({ children, href, tone = "secondary" }: {
  children: ReactNode; href: string; tone?: "primary" | "secondary" | "quiet";
}) {
  return <a className={"button button-" + tone} href={href}>{children}</a>;
}

export function Pill({ children, tone = "muted" }: {
  children: ReactNode; tone?: "muted" | "good" | "warn" | "bad" | "indigo";
}) {
  return <span className={"pill pill-" + tone}><span className="pill-dot" />{children}</span>;
}

export function PageHeader({ title, description, actions }: { title: string; description: string; actions?: ReactNode }) {
  return <header className="page-heading"><div><h1>{title}</h1><p>{description}</p></div>{actions && <div className="heading-actions">{actions}</div>}</header>;
}

export function SectionTitle({ title, children }: { title: string; children?: ReactNode }) {
  return <div className="section-title"><h2>{title}</h2>{children}</div>;
}

export function Panel({ children, className = "" }: { children: ReactNode; className?: string }) {
  return <section className={"panel " + className}>{children}</section>;
}

export function Empty({ title, detail, action }: { title: string; detail?: string; action?: ReactNode }) {
  return <div className="empty"><CircleHelp aria-hidden size={23} /><strong>{title}</strong>{detail && <p>{detail}</p>}{action}</div>;
}

export function Notice({ children, kind = "error" }: { children: ReactNode; kind?: "error" | "info" | "success" }) {
  const Icon = kind === "success" ? Check : AlertCircle;
  return <div className={"notice notice-" + kind} role={kind === "error" ? "alert" : "status"}><Icon size={17} /><div>{children}</div></div>;
}

export function Loading({ label = "正在加载" }: { label?: string }) {
  return <div className="loading" role="status"><LoaderCircle size={16} className="spin" />{label}</div>;
}

export function Field({ label, hint, children }: { label: string; hint?: string; children: ReactNode }) {
  return <label className="field"><span className="field-label">{label}</span>{children}{hint && <small>{hint}</small>}</label>;
}

export function Choice({ label, value, onChange, options, placeholder = "请选择", disabled }: {
  label: string; value: string; onChange: (value: string) => void; options: Array<{ value: string; label: string }>;
  placeholder?: string; disabled?: boolean;
}) {
  return <Select.Root value={value || undefined} onValueChange={onChange} disabled={disabled}>
    <Select.Trigger className="select-trigger" aria-label={label}>
      <Select.Value placeholder={placeholder} /><Select.Icon><ChevronDown size={15} /></Select.Icon>
    </Select.Trigger>
    <Select.Portal container={portalHost()}>
      <Select.Content className="select-menu" position="popper" sideOffset={5} collisionPadding={12}>
        <Select.Viewport>
          {options.map(option => <Select.Item className="select-item" key={option.value} value={option.value}>
            <Select.ItemText>{option.label}</Select.ItemText><Select.ItemIndicator><Check size={14} /></Select.ItemIndicator>
          </Select.Item>)}
        </Select.Viewport>
      </Select.Content>
    </Select.Portal>
  </Select.Root>;
}

export function Modal({ open, onOpenChange, title, description, children, drawer = false, className = "" }: {
  open: boolean; onOpenChange: (open: boolean) => void; title: string; description: string;
  children: ReactNode; drawer?: boolean; className?: string;
}) {
  return <Dialog.Root open={open} onOpenChange={onOpenChange}>
    <Dialog.Portal container={portalHost()}>
      <Dialog.Overlay className="overlay" />
      <Dialog.Content className={(drawer ? "drawer" : "modal") + (className ? " " + className : "")}>
        <div className="dialog-heading">
          <div><Dialog.Title>{title}</Dialog.Title><Dialog.Description>{description}</Dialog.Description></div>
          <Dialog.Close asChild><button className="icon-button" type="button" aria-label="关闭"><X size={20} /></button></Dialog.Close>
        </div>
        {children}
      </Dialog.Content>
    </Dialog.Portal>
  </Dialog.Root>;
}

export function Menu({ label, trigger, items }: {
  label: string; trigger?: ReactNode;
  items: Array<{ label: string; icon?: ReactNode; onSelect: () => void; danger?: boolean }>;
}) {
  return <Dropdown.Root>
    <Dropdown.Trigger asChild>
      <button className={trigger ? "account-button" : "icon-button"} aria-label={label}>
        {trigger || <MoreHorizontal size={19} />}
      </button>
    </Dropdown.Trigger>
    <Dropdown.Portal container={portalHost()}>
      <Dropdown.Content className="dropdown-menu" align="end" sideOffset={8} collisionPadding={12}>
        {items.map(item => <Dropdown.Item key={item.label} className={"dropdown-item" + (item.danger ? " danger" : "")} onSelect={item.onSelect}>
          {item.icon}{item.label}
        </Dropdown.Item>)}
      </Dropdown.Content>
    </Dropdown.Portal>
  </Dropdown.Root>;
}

export function InlineLink({ href, children }: { href: string; children: ReactNode }) {
  return <a className="inline-link" href={href}>{children}<ArrowRight size={15} /></a>;
}

export function Meter({ value, label }: { value: number; label: string }) {
  return <div className="meter" role="progressbar" aria-label={label} aria-valuenow={Math.round(value)} aria-valuemin={0} aria-valuemax={100}>
    <span style={{ width: Math.min(100, Math.max(0, value)) + "%" }} />
  </div>;
}
