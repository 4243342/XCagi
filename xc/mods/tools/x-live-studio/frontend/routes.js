import { modView } from '@/router/modViews'
import manifest from '../manifest.json'

export const modMenu = manifest.frontend.menu
export const modRoutes = [{
  path: modMenu[0].path,
  name: modMenu[0].id,
  component: modView(manifest.id, 'LiveStudioView.vue'),
  meta: { title: manifest.name, mod: manifest.id },
}]
