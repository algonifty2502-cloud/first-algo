import { startCompat } from './compat'
import React from 'react'
import ReactDOM from 'react-dom/client'
import App from './App'
import { startPwa } from './pwa'
import './style.css'
import './theme.css'
import './dark.css'

const root = document.getElementById('root')!
startCompat(root)

ReactDOM.createRoot(root).render(
  <React.StrictMode><App /></React.StrictMode>,
)

startPwa()
