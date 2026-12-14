import DocumentChatPopup from './DocumentChatPopup.vue';
import { createAndMountApp } from '../../utils/vue-utils';
import { vueI18n } from '../../i18n';
import peachjam from '../../peachjam';

let chatPopup: any = null;

export class DocumentChatOpenButton {
  constructor (root: HTMLElement) {
    root.addEventListener('click', () => {
      if (chatPopup) {
        chatPopup.show();
      }
    });
  }
}

export class DocumentChatFloatingButton {
  constructor (documentId: string) {
    if (peachjam.config.chat.enabled) {
      this.setup(documentId);
    }
  }

  setup (documentId: string) {
    const div = document.createElement('div');
    document.body.appendChild(div);
    chatPopup = createAndMountApp({
      component: DocumentChatPopup,
      props: {
        documentId: documentId,
        assistantName: peachjam.config.chat.assistantName
      },
      use: [vueI18n],
      mountTarget: div
    });
  }
}
