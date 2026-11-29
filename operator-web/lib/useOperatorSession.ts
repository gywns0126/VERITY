"use client"

import { useEffect, useState, useSyncExternalStore } from "react"
import { getStoredOperatorOwner, refreshAuth, SESSION_KEY } from "./auth"
import { captureOAuthHash, SESSION_CHANGED_EVENT } from "./supabase"

function subscribe(onChange: () => void) {
    function onStorage(event: StorageEvent) {
        if (event.key === SESSION_KEY || event.key === null) onChange()
    }
    window.addEventListener("storage", onStorage)
    window.addEventListener(SESSION_CHANGED_EVENT, onChange)
    window.addEventListener("focus", onChange)
    return () => {
        window.removeEventListener("storage", onStorage)
        window.removeEventListener(SESSION_CHANGED_EVENT, onChange)
        window.removeEventListener("focus", onChange)
    }
}

const serverOwner = () => null

/** Wait for a renewable session before rendering or redirecting on any entry route. */
export function useOperatorSession(page: "private"): string | null
export function useOperatorSession(page: "login"): boolean
export function useOperatorSession(page: "private" | "login"): string | null | boolean {
    const owner = useSyncExternalStore(subscribe, getStoredOperatorOwner, serverOwner)
    const [verified, setVerified] = useState<{ owner: string | null; allowed: boolean } | null>(null)
    useEffect(() => {
        let active = true
        let timer: ReturnType<typeof setInterval> | undefined
        captureOAuthHash()
        function reportOwnerChange() {
            if (getStoredOperatorOwner() === owner) return false
            window.dispatchEvent(new Event(SESSION_CHANGED_EVENT))
            return true
        }
        async function check() {
            if (!active || reportOwnerChange()) return
            const allowed = await refreshAuth() && owner !== null
            if (!active || reportOwnerChange()) return
            if ((page === "private") !== allowed) {
                active = false
                clearInterval(timer)
                setVerified(null)
                window.location.replace(allowed ? "/" : "/login")
                return
            }
            setVerified(previous => previous?.owner === owner && previous.allowed === allowed
                ? previous : { owner, allowed })
            if (page === "private" && timer === undefined) {
                timer = setInterval(() => { void check() }, 60_000)
            }
        }
        void check()
        return () => {
            active = false
            clearInterval(timer)
        }
    }, [owner, page])
    if (page === "login") return verified?.owner === owner && !verified.allowed
    return verified?.owner === owner && verified.allowed ? owner : null
}
