import { MotionConfig } from 'motion/react'
import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { HashRouter } from 'react-router'
import { TooltipProvider } from '@/components/ui/tooltip'
import { consumeAuthLandingParams } from '@/lib/auth'
import './index.css'
import App from './App.tsx'

consumeAuthLandingParams()

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <MotionConfig reducedMotion="user">
      <TooltipProvider>
        <HashRouter>
          <App />
        </HashRouter>
      </TooltipProvider>
    </MotionConfig>
  </StrictMode>,
)
