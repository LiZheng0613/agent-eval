/**
 * 遮罩关闭：保留「点击遮罩关闭」，但不把「从内容区拖到遮罩上松开」当成点击。
 *
 * 仅在遮罩上按下鼠标时记录 armed；click 时再次确认 click 的 target 仍是遮罩
 * 才关闭。这样在抽屉 / 弹窗内选中文字、把鼠标拖到遮罩上松开时，浏览器即使
 * 把 click 派发到共同祖先（遮罩），也不会误关并丢失已填写内容。
 */
import { onBeforeUnmount, onMounted } from 'vue'

export interface BackdropDismissHandlers {
  onBackdropPointerDown: (event: PointerEvent) => void
  onBackdropClick: (event: MouseEvent) => void
}

export function useBackdropDismiss(
  onDismiss: () => void,
  enabled: () => boolean = () => true,
): BackdropDismissHandlers {
  let armed = false

  // 捕获阶段先重置：任何一次 pointerdown 都从「未武装」开始，
  // 随后只有真正命中遮罩的 pointerdown 才会再次置为 true。
  function resetArmed(): void {
    armed = false
  }

  function onBackdropPointerDown(event: PointerEvent): void {
    armed =
      enabled() &&
      event.button === 0 &&
      event.target === event.currentTarget
  }

  function onBackdropClick(event: MouseEvent): void {
    const shouldClose =
      armed &&
      enabled() &&
      event.target === event.currentTarget
    armed = false
    if (shouldClose) onDismiss()
  }

  onMounted(() => window.addEventListener('pointerdown', resetArmed, true))
  onBeforeUnmount(() => window.removeEventListener('pointerdown', resetArmed, true))

  return { onBackdropPointerDown, onBackdropClick }
}
