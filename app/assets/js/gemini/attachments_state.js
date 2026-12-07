
(selectors) => {
  const previews = Array.from(document.querySelectorAll('uploader-file-preview')).map(el => {
    const isLoading = !!el.querySelector('.gem-attachment-content.loading, mat-spinner');
    const isImage = !!el.querySelector('gem-media-attachment, img.gem-attachment-style-img');
    const nameEl = el.querySelector('.gem-attachment-text');
    const name = (nameEl ? nameEl.innerText : el.innerText || '').replace(/\s+/g, ' ').trim();
    return { name, isImage, loading: isLoading };
  });
  return previews;
}
