# bgremove as a Cabanon app

The same web page and server as standalone, in a container that Cabanon
starts, signs people in to, and shows in its shell
([proxied frontend](https://github.com/lib-fr/Cabanon/blob/main/docs/app-creators/manifest-v2.md)).

- **Private:** pictures are processed in memory and never stored. The three
  models (`u2net`, `isnet-general-use`, `u2net_human_seg`) are in the image,
  so nothing is downloaded when it runs.
- **Language:** follows the person's language in Cabanon, unless they chose
  one on the page.
- **Limits:** one picture at a time, 3 GB of memory, 2 CPUs. Alpha matting
  needs the most: it reduces pictures to 2 megapixels; without it they keep
  their size up to 16.

## Install or update

Build the image and load it on the server, as root there:

```sh
nix build .#cabanon-image -o cabanon-image.tar
scp cabanon-image.tar root@SERVER:/tmp/
ssh root@SERVER cabanon-podman load -i /tmp/cabanon-image.tar
```

Copy this directory to the server as a package, then install or update it as
an admin in **Applications**. `scripts/bump-version.sh` keeps the versions
here and in the image in step with the rest.
