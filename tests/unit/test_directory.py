import base64
import glob
import json
import os
import shutil
import tempfile
from unittest import mock

import yaml

from tests.unit import base
from chirp import chirp_common
from chirp import directory


class TestDirectory(base.BaseTest):
    def cleanUp(self):
        shutil.rmtree(self.tempdir)

    def setUp(self):
        super(TestDirectory, self).setUp()
        self.tempdir = tempfile.mkdtemp()
        directory.enable_reregistrations()

        class FakeAlias(chirp_common.Alias):
            VENDOR = 'Taylor'
            MODEL = 'Barmaster 2000'
            VARIANT = 'A'

        @directory.register
        class FakeRadio(chirp_common.CloneModeRadio):
            VENDOR = 'Dan'
            MODEL = 'Foomaster 9000'
            VARIANT = 'R'
            ALIASES = [FakeAlias]

            @classmethod
            def match_model(cls, file_data, image_file):
                return file_data == b'thisisrawdata'

        self.test_class = FakeRadio

    def _test_detect_finds_our_class(self, tempfn):
        radio = directory.get_radio_by_image(tempfn)
        self.assertTrue(isinstance(radio, self.test_class))
        return radio

    def test_detect_with_no_metadata(self):
        fn = os.path.join(self.tempdir, 'testfile')
        with open(fn, 'wb') as f:
            f.write(b'thisisrawdata')
            f.flush()
        self._test_detect_finds_our_class(fn)

    def test_detect_with_metadata_base_class(self):
        fn = os.path.join(self.tempdir, 'testfile')
        with open(fn, 'wb') as f:
            f.write(b'thisisrawdata')
            f.write(self.test_class.MAGIC + b'-')
            f.write(self.test_class(None)._make_metadata())
            f.flush()
        self._test_detect_finds_our_class(fn)

    def test_detect_with_metadata_alias_class(self):
        fn = os.path.join(self.tempdir, 'testfile')
        with open(fn, 'wb') as f:
            f.write(b'thisisrawdata')
            f.write(self.test_class.MAGIC + b'-')
            FakeAlias = self.test_class.ALIASES[0]
            fake_metadata = base64.b64encode(json.dumps(
                {'vendor': FakeAlias.VENDOR,
                 'model': FakeAlias.MODEL,
                 'variant': FakeAlias.VARIANT,
                 }).encode())
            f.write(fake_metadata)
            f.flush()
        radio = self._test_detect_finds_our_class(fn)
        self.assertEqual('Taylor', radio.VENDOR)
        self.assertEqual('Barmaster 2000', radio.MODEL)
        self.assertEqual('A', radio.VARIANT)

    def _write_compat_metadata(self, fn, vendor, model, variant=''):
        with open(fn, 'wb') as f:
            f.write(b'thisisrawdata')
            f.write(self.test_class.MAGIC + b'-')
            f.write(base64.b64encode(json.dumps(
                {'vendor': vendor,
                 'model': model,
                 'variant': variant}).encode()))
            f.flush()

    def test_detect_with_metadata_compat(self):
        fn = os.path.join(self.tempdir, 'testfile')
        old_ident = ('Old Vendor', 'Old Model')
        with mock.patch.dict(directory.MODEL_COMPAT,
                             {old_ident: ('Dan', 'Foomaster 9000', 'R')}):
            self._write_compat_metadata(fn, *old_ident)
            radio = self._test_detect_finds_our_class(fn)
        self.assertEqual('Dan', radio.VENDOR)
        self.assertEqual('Foomaster 9000', radio.MODEL)
        self.assertEqual('R', radio.VARIANT)

    def test_detect_with_metadata_compat_variant(self):
        fn = os.path.join(self.tempdir, 'testfile')
        old_ident = ('Dan', 'Foomaster 9000', 'OldVariant')
        with mock.patch.dict(directory.MODEL_COMPAT,
                             {old_ident: ('Dan', 'Foomaster 9000', 'R')}):
            self._write_compat_metadata(fn, *old_ident)
            radio = self._test_detect_finds_our_class(fn)
        self.assertEqual('R', radio.VARIANT)


class TestModelCompat(base.BaseTest):
    def test_model_compat(self):
        with mock.patch.dict(directory.MODEL_COMPAT, clear=True):
            @directory.model_compat('OldVendor', 'OldModel')
            class NewRadio(chirp_common.Alias):
                VENDOR = 'NewVendor'
                MODEL = 'NewModel'

            self.assertEqual(
                ('NewVendor', 'NewModel', ''),
                directory.MODEL_COMPAT[('OldVendor', 'OldModel')])

    def test_model_compat_variant(self):
        with mock.patch.dict(directory.MODEL_COMPAT, clear=True):
            @directory.model_compat('OldVendor', 'OldModel', 'OldVariant')
            class NewRadio(chirp_common.Alias):
                VENDOR = 'NewVendor'
                MODEL = 'NewModel'
                VARIANT = 'NewVariant'

            self.assertEqual(
                ('NewVendor', 'NewModel', 'NewVariant'),
                directory.MODEL_COMPAT[
                    ('OldVendor', 'OldModel', 'OldVariant')])


class TestModelCompatImages(base.BaseTest):
    def setUp(self):
        super().setUp()
        directory.import_drivers()

    def _compat_key(self, metadata):
        ident = (metadata.get('vendor'), metadata.get('model'))
        variant = metadata.get('variant')
        if variant:
            ident += (variant,)
        return ident

    def _find_rclass(self, ident):
        matches = []
        for rclass in directory.DRV_TO_RADIO.values():
            for alias in [rclass] + rclass.ALIASES:
                if (alias.VENDOR, alias.MODEL, alias.VARIANT) == ident:
                    matches.append(rclass)
                    break
        return matches

    def test_compat_images(self):
        """Verify old images are detected as their renamed models.

        Every image in tests/images/compat must have a MODEL_COMPAT
        entry for its old identity, and every MODEL_COMPAT entry must
        have an image. The images should detect as the class and
        identity that MODEL_COMPAT says they were renamed to.
        """
        path = os.path.join(os.path.dirname(__file__), '..', 'images',
                            'compat')
        images = sorted(glob.glob(os.path.join(path, '*.img')))
        self.assertNotEqual([], images)

        image_keys = set()
        for image in images:
            with open(image, 'rb') as f:
                filedata = f.read()
            _, metadata = chirp_common.CloneModeRadio._strip_metadata(filedata)

            old_ident = self._compat_key(metadata)
            if old_ident in directory.MODEL_COMPAT:
                compat_key = old_ident
            elif old_ident[:2] in directory.MODEL_COMPAT:
                compat_key = old_ident[:2]
            else:
                self.fail('%s (%s) is not in MODEL_COMPAT' % (
                    os.path.basename(image), old_ident))
            image_keys.add(compat_key)

            new_ident = directory.MODEL_COMPAT[compat_key]
            radio = directory.get_radio_by_image(image)
            self.assertEqual(
                new_ident, (radio.VENDOR, radio.MODEL, radio.VARIANT),
                '%s did not detect as %s' % (
                    os.path.basename(image), new_ident))

            rclasses = self._find_rclass(new_ident)
            self.assertEqual(
                1, len(rclasses),
                'Could not find a unique class for %s' % (new_ident,))
            self.assertIsInstance(radio, rclasses[0])

        self.assertEqual(
            set(directory.MODEL_COMPAT), image_keys,
            'MODEL_COMPAT and tests/images/compat do not match')


class TestImageDetection(base.BaseTest):
    def test_clone_mode_radio_requires_metadata(self):
        class NewRadio(chirp_common.CloneModeRadio):
            _memsize = 16

        self.assertFalse(NewRadio.match_model(b'0' * 16, 'test.img'))

    def test_legacy_image_detect_matches_memory_size(self):
        class OldRadio(chirp_common.CloneModeRadio):
            _memsize = 16

            @classmethod
            def match_model(cls, filedata, filename):
                return cls._memsize and len(filedata) == cls._memsize

        self.assertTrue(OldRadio.match_model(b'0' * 16, 'test.img'))
        self.assertFalse(OldRadio.match_model(b'0' * 15, 'test.img'))


class TestDetectBruteForce(base.BaseTest):
    def test_detect_all(self):
        # Attempt a brute-force detection of all test images.
        #
        # This confirms that no test image is detected by more than one
        # radio class. If it is, fail and report those classes.

        path = os.path.dirname(__file__)
        path = os.path.join(path, '..', 'images', '*.img')
        test_images = glob.glob(path)
        self.assertNotEqual(0, len(test_images))
        for image in test_images:
            detections = []
            filedata = open(image, 'rb').read()
            for cls in directory.RADIO_TO_DRV:
                if not hasattr(cls, 'match_model'):
                    continue
                if cls.match_model(filedata, image):
                    detections.append(cls)
            if len(detections) > 1:
                raise Exception('Detection of %s failed: %s' % (image,
                                                                detections))


class TestAliasMap(base.BaseTest):
    def test_uniqueness(self):
        directory_models = {}
        for rclass in directory.DRV_TO_RADIO.values():
            for cls in [rclass] + rclass.ALIASES:
                # Make sure there are no duplicates
                directory_models.setdefault(cls.VENDOR, set())
                fullmodel = '%s%s' % (cls.MODEL, cls.VARIANT)
                self.assertNotIn(fullmodel,
                                 directory_models[cls.VENDOR])
                directory_models[cls.VENDOR].add(fullmodel)

        aliases = yaml.load(open(os.path.join(os.path.dirname(__file__),
                                              '..', '..', 'chirp', 'share',
                                              'model_alias_map.yaml')).read(),
                            Loader=yaml.FullLoader)
        for vendor, models in sorted(aliases.items()):
            directory_models.setdefault(vendor, set())
            my_aliases = set([x['model'] for x in models])
            vendor = vendor.split('/')[0]
            for model in models:
                # Make sure the thing we tell users to use is in the
                # directory
                try:
                    alt_vendor, alt_model = model['alt'].split(' ', 1)
                except ValueError:
                    alt_vendor = vendor
                    alt_model = model['alt']

                # Aliases may reference other aliases?
                self.assertIn(alt_model,
                              directory_models[alt_vendor] | my_aliases,
                              '%s %s not found for %s %s' % (
                                  alt_vendor, alt_model,
                                  vendor, model['model']))

                # Make sure the alias model is NOT in the directory
                # before we add it to ensure there are no duplicates
                self.assertNotIn(model['model'], directory_models[vendor])
                directory_models[vendor].add(model['model'])


class TestDetectedBy(base.BaseTest):
    @mock.patch('chirp.directory.DRV_TO_RADIO', new={})
    @mock.patch('chirp.directory.RADIO_TO_DRV', new={})
    def test_detected_isolation(self):
        @directory.register
        class BaseRadio(chirp_common.CloneModeRadio):
            VENDOR = 'CHIRP'
            MODEL = 'Base'

        @directory.register
        class SubRadio1(BaseRadio):
            MODEL = 'Sub1'

        @directory.register
        @directory.detected_by(SubRadio1)
        class SubRadio2(SubRadio1):
            MODEL = 'Sub2'

        # BaseRadio should not think it detects the subs
        self.assertEqual([BaseRadio], BaseRadio.detected_models())

        # Sub1 detects both itself and Sub2
        self.assertEqual([SubRadio1, SubRadio2], SubRadio1.detected_models())

        # If include_self=False, Sub1 should not include itself
        self.assertEqual([SubRadio2],
                         SubRadio1.detected_models(include_self=False))

        # Sub2 does not also detect Sub1
        self.assertEqual([SubRadio2], SubRadio2.detected_models())

    @mock.patch('chirp.directory.DRV_TO_RADIO', new={})
    @mock.patch('chirp.directory.RADIO_TO_DRV', new={})
    def test_detected_include_self(self):
        class BaseRadio(chirp_common.CloneModeRadio):
            VENDOR = 'CHIRP'
            MODEL = 'Base'

        @directory.register
        @directory.detected_by(BaseRadio)
        class SubRadio(BaseRadio):
            MODEL = 'Sub'

        # BaseRadio should not include itself since it is not registered
        self.assertEqual([SubRadio], BaseRadio.detected_models())
