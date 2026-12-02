import { describe, expect, it } from 'vitest';
import { galleryIndexPhoto, mapPhoto } from './store';
import type { Photo as BackendPhoto } from '../../types/uiTypes';
import type { SortIndexRow } from '../../services/localSortIndex';

describe('undated photos', () => {
    it('are not dated by their upload time', () => {
        const photo = mapPhoto({
            filename: 'scan.jpg', captureDate: null, dateSource: 'none',
            uploadDate: '2026-12-01T10:00:00Z', lastModified: '2026-12-01T10:00:00Z',
        } as BackendPhoto, null);
        expect(photo.dateLabel).toBe('Undated');
        expect(photo.year).toBe(0);
        expect(photo.captureDate).toBeNull();
        expect(photo.dateSource).toBe('none');
    });

    it('stay undated when they come from the sort index', () => {
        const row = { filename: 'scan.jpg', captureDate: null, dateSource: 'none', rating: 0, likes: 0, uploadDate: '2026-12-01T10:00:00Z' } as SortIndexRow;
        const photo = galleryIndexPhoto(row, null);
        expect(photo.dateLabel).toBe('Undated');
        expect(photo.dateSource).toBe('none');
    });

    it('show a date set by hand', () => {
        const photo = mapPhoto({ filename: 'scan.jpg', captureDate: '1998-07-14T12:00:00', dateSource: 'user' } as BackendPhoto, null);
        expect(photo.dateLabel).toBe('Jul 14, 1998');
        expect(photo.dateSource).toBe('user');
    });
});
