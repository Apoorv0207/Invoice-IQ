import { useState, useEffect, useCallback, useRef } from 'react'
import { getInvoices, getStats, getInvoice } from '../utils/api'

export function useInvoices(statusFilter = null) {
  const [invoices, setInvoices] = useState([])
  const [stats, setStats] = useState({})
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState(null)
  // Render's free tier sleeps when idle: the first request can take ~1 min.
  const [waking, setWaking] = useState(false)
  const loadedOnce = useRef(false)
  const wakeRetries = useRef(0)
  const intervalRef = useRef(null)

  const fetchAll = useCallback(async () => {
    const slowTimer = loadedOnce.current ? null : setTimeout(() => setWaking(true), 4000)
    try {
      setLoading(true)
      const [invData, statsData] = await Promise.all([
        getInvoices(statusFilter),
        getStats()
      ])
      const fetchedInvoices = invData.invoices || []
      setInvoices(fetchedInvoices)
      setStats(statsData)
      loadedOnce.current = true
      setWaking(false)
      setError(null)

      // Check if any invoice is still processing
      const hasProcessing = fetchedInvoices.some(inv => inv.status === 'processing')

      if (hasProcessing) {
        // Poll every 5 seconds only while something is processing
        if (!intervalRef.current) {
          intervalRef.current = setInterval(fetchAll, 5000)
        }
      } else {
        // Nothing processing — stop polling
        if (intervalRef.current) {
          clearInterval(intervalRef.current)
          intervalRef.current = null
        }
      }
    } catch (err) {
      setError(err.message)
      // Server still waking up: keep retrying for ~2 minutes before giving up.
      if (!loadedOnce.current && wakeRetries.current < 24) {
        wakeRetries.current += 1
        setWaking(true)
        setTimeout(fetchAll, 5000)
      } else {
        setWaking(false)
      }
    } finally {
      clearTimeout(slowTimer)
      setLoading(false)
    }
  }, [statusFilter])

  useEffect(() => {
    fetchAll()
    return () => {
      if (intervalRef.current) {
        clearInterval(intervalRef.current)
        intervalRef.current = null
      }
    }
  }, [fetchAll])

  return { invoices, stats, loading, error, waking, loadedOnce: loadedOnce.current, refetch: fetchAll }
}

export function useInvoice(id) {
  const [invoice, setInvoice] = useState(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState(null)
  const intervalRef = useRef(null)

  const fetchInvoice = useCallback(async () => {
    if (!id) return
    try {
      setLoading(true)
      const data = await getInvoice(id)
      setInvoice(data)

      // Only poll while this invoice is still processing
      if (data.status === 'processing') {
        if (!intervalRef.current) {
          intervalRef.current = setInterval(fetchInvoice, 3000)
        }
      } else {
        // Done processing — stop polling
        if (intervalRef.current) {
          clearInterval(intervalRef.current)
          intervalRef.current = null
        }
      }
    } catch (err) {
      setError(err.message)
    } finally {
      setLoading(false)
    }
  }, [id])

  useEffect(() => {
    fetchInvoice()
    return () => {
      if (intervalRef.current) {
        clearInterval(intervalRef.current)
        intervalRef.current = null
      }
    }
  }, [fetchInvoice])

  return { invoice, loading, error, refetch: fetchInvoice }
}